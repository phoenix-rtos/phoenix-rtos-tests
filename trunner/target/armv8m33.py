from pathlib import Path
from typing import List, Optional, Sequence, TextIO, Tuple

from trunner.ctx import TestContext
from trunner.dut import Dut, SerialDut
from trunner.host import Host
from trunner.harness import (
    IntermediateHarness,
    PloHarness,
    PloRamSyspageLoader,
    ShellHarness,
    TestStartRunningHarness,
    Rebooter,
    RebooterHarness,
    HarnessBuilder,
    FlashError,
)
from trunner.tools import PyocdProcess, PyocdError
from trunner.types import AppOptions, FileOptions, TestOptions, TestResult, TestStage
from .base import TargetBase, find_port


class ARMv8M33Rebooter(Rebooter):
    # NOTE: changing boot modes not needed/supported for this target

    def __call__(self, flash=False, hard=False):
        """Sets flash mode and perform hard or soft & debugger reboot based on `hard` flag."""

        if hard and self.host.has_gpio():
            self._reboot_dut_gpio(hard=hard)
        else:
            self._reboot_by_debugger()

    def _reboot_by_debugger(self):
        PyocdProcess(target="mcxn947").reset()
        self.dut.clear_buffer()


class MCXN947SyspageLoader(PloRamSyspageLoader):
    """Loads app binaries and file blobs into RAM via pyocd and registers them with PLO on MCXN947."""

    source_device = "ramdev"
    destination_map = "ram"
    load_offset = 0x25000
    ram_addr = 0x20000000
    page_sz = 0x200

    def __init__(
        self,
        dut: Dut,
        apps: Sequence[AppOptions],
        app_host_dir: Path,
        files: Sequence[FileOptions] = (),
        root_dir: Optional[Path] = None,
    ):
        super().__init__(dut, apps, files, root_dir)
        self.app_host_dir = app_host_dir

    def _files_offset(self) -> int:
        offset = self.load_offset
        for app in self.apps:
            offset += self._aligned_size(self.app_host_dir / Path(app.file))
        return offset

    def _ram_images(self) -> List[Tuple[Path, int]]:
        """Returns (host path, RAM address) of every app binary and file blob, in syspage order."""
        images = []
        offset = self.load_offset

        for app in self.apps:
            path = (self.app_host_dir / Path(app.file)).resolve()
            images.append((path, self.ram_addr + offset))
            offset += self._aligned_size(path)

        for f in self.files:
            path = (self._root_dir / Path(f.file).relative_to("/")).resolve()
            images.append((path, self.ram_addr + offset))
            offset += self._aligned_size(path)

        return images

    def write_to_ram_and_reset(self) -> None:
        """Writes app binaries and file blobs into the target RAM and resets it, in one pyocd session."""
        commands, expected = [], []
        for path, addr in self._ram_images():
            commands.append(f"loadmem {addr:#x} {path}")
            expected.append(f"Loaded {path.stat().st_size} bytes to 0x{addr:08x}")

        commands.append("reset")
        expected.append("Resetting target")

        PyocdProcess(
            target="mcxn947",
            extra_args=[
                "-Oconnect_mode=halt",
                "-Oresume_on_disconnect=True",
                "-Oenable_multicore_debug=True",
            ],
        ).commander(commands, expected)

    def __call__(self) -> None:
        """Registers binaries already written to RAM in plo (plo prompt must be active)."""
        self._register_apps_in_plo(self.load_offset, self.app_host_dir)
        self._register_files_in_plo(self._files_offset())


class MCXN947RamWriterHarness(IntermediateHarness):
    """Writes test binaries into RAM and resets the target before entering plo."""

    def __init__(self, loader: MCXN947SyspageLoader, dut: Dut):
        super().__init__()
        self.loader = loader
        self.dut = dut

    def __call__(self, result: TestResult) -> TestResult:
        result.set_stage(TestStage.FLASH)
        self.loader.write_to_ram_and_reset()
        self.dut.clear_buffer()
        return self.next_harness(result)


class MCXN94xTarget(TargetBase):
    rootfs = False
    image_file = "phoenix.disk"

    def __init__(self, host: Host, port: Optional[str] = None, baudrate: int = 115200):
        self.host = host
        if port is None:
            # When using hard reboot (rpi), an external uart converter is used to not loose output.
            # NOTE: For standalone testing, a connection error may occur, usually setting reset_type to
            # emulated in flash_dut helps, but in the worst case scenario it may require excessive steps.
            if self.host.has_gpio():
                port = find_port(r"USB.{,8}Serial")
            else:
                port = find_port("MCU-link")

        self.dut = SerialDut(port, baudrate, encoding="utf-8", codec_errors="ignore")
        self.rebooter = ARMv8M33Rebooter(host, self.dut)
        super().__init__()

    @classmethod
    def from_context(cls, ctx: TestContext):
        return cls(ctx.host, ctx.port, ctx.baudrate)

    def flash_dut(self, host_log: TextIO):
        try:
            # Performing a hard reboot to ensure a stable test run
            if self.host.has_gpio():
                self.rebooter(hard=True)

            PyocdProcess(
                cwd=self.boot_dir(),
                host_log=host_log,
                extra_args=[
                    "-e=auto",
                    "--format=bin",
                    "-Oconnect_mode=halt",
                    "-Oenable_multicore_debug=True",
                ],
                target="mcxn947",
            ).load(load_file=self.image_file)

        except FileNotFoundError as e:
            raise FlashError(msg=str(e)) from e
        except PyocdError as e:
            raise FlashError(msg=str(e)) from e

    def build_test(self, test: TestOptions):
        builder = HarnessBuilder()

        syspage_loader = None
        if test.bootloader is not None and (test.bootloader.apps or test.bootloader.files):
            syspage_loader = MCXN947SyspageLoader(
                dut=self.dut,
                apps=test.bootloader.apps,
                app_host_dir=self.root_dir() / test.shell.path,
                files=test.bootloader.files,
                root_dir=self.root_dir(),
            )

        if syspage_loader is not None:
            builder.add(MCXN947RamWriterHarness(syspage_loader, self.dut))

        elif test.should_reboot:
            builder.add(RebooterHarness(self.rebooter))

        if test.bootloader is not None:
            builder.add(PloHarness(self.dut, syspage_loader=syspage_loader))

        if test.shell is not None:
            builder.add(
                ShellHarness(
                    self.dut,
                    self.shell_prompt,
                    test.shell.cmd,
                    # /dev/klogctl support missing on this target.
                    # related to issue :https://github.com/phoenix-rtos/phoenix-rtos-project/issues/948
                    suppress_dmesg=False,
                )
            )
        else:
            builder.add(TestStartRunningHarness())

        builder.add(test.harness)

        return builder.get_harness()


class MCXN94xCPU0Target(MCXN94xTarget):
    name = "armv8m33-mcxn94x-frdm"


class MCXN94xCPU1Target(MCXN94xTarget):
    name = "armv8m33-mcxn94x-frdm_cpu1"
