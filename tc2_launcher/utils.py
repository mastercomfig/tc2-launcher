import os
import sys

VERSION = (1, 1, 8)
VERSION_STR = ".".join(map(str, VERSION))
DEV_INSTANCE = not getattr(sys, "frozen", False)


def init_runtime_env():
    # Clear out custom DLL search path on frozen Windows builds
    if sys.platform == "win32" and not DEV_INSTANCE:
        import ctypes

        ctypes.windll.kernel32.SetDllDirectoryW(None)

    if sys.stdout is None:
        sys.stdout = open(os.devnull, "w")
    if sys.stderr is None:
        sys.stderr = open(os.devnull, "w")

    # TODO: pyinstaller workaround for XDG_DATA_DIRS until #9422 is merged
    xdg_data_dirs = os.getenv("XDG_DATA_DIRS")
    if xdg_data_dirs and os.pathsep not in xdg_data_dirs:
        os.environ["XDG_DATA_DIRS"] = (
            xdg_data_dirs
            + os.pathsep
            + "/usr/local/share/"
            + os.pathsep
            + "/usr/share/"
        )

