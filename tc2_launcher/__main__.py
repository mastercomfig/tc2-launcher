import argparse
import asyncio
import multiprocessing
import os
import re
import sys
import threading
import traceback
import urllib.parse
from pathlib import Path
from shutil import copyfile
from time import sleep
from timeit import default_timer as timer
from typing import Any, Optional

if os.name == "posix":
    import stat

from tc2_launcher import logger
from tc2_launcher.env import register_url_handler
from tc2_launcher.gui import (
    HANDOFF_PORT_ENV,
    is_native_webview_supported,
    start_fallback_updater_gui,
    start_gui,
    start_gui_separate,
    stop_fallback_gui,
)
from tc2_launcher.run import (
    clean_self_update,
    default_dest_dir,
    get_game_dir,
    launch_game,
    set_launch_options,
    update_archive,
    update_self,
)
from tc2_launcher.utils import DEV_INSTANCE, VERSION_STR, init_runtime_env

use_updater_gui = True


class _WindowsUpdater:
    def __init__(self):
        self._lock = threading.Lock()
        self._stop_event = threading.Event()
        self._close_proc_event: Any = None
        self._proc: Optional[multiprocessing.Process] = None
        self._thread: Optional[threading.Thread] = None

    def start(self):
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()

    def _run(self):
        if self._stop_event.wait(0.5):
            return
        with self._lock:
            if self._stop_event.is_set():
                return
            p, close_event = start_gui_separate(
                "update", frameless=True, easy_drag=True, resizable=False
            )
            self._proc = p
            self._close_proc_event = close_event

    def close(self):
        self._stop_event.set()
        thread = self._thread
        self._thread = None
        if thread is not None:
            thread.join(timeout=5.0)

        with self._lock:
            proc = self._proc
            close_event = self._close_proc_event
            self._proc = None
            self._close_proc_event = None

        if close_event is not None:
            close_event.set()

        if proc is not None:
            proc.join(timeout=3.0)
            if proc.is_alive():
                proc.terminate()
                proc.join(timeout=1.0)
                if proc.is_alive():
                    proc.kill()
                    proc.join(timeout=1.0)


_windows_updater: Optional[_WindowsUpdater] = None
_linux_stop_event: Optional[asyncio.Event] = None
_linux_updater_task: Optional[asyncio.Task] = None


async def _linux_updater_worker(stop_event: asyncio.Event):
    try:
        await asyncio.wait_for(stop_event.wait(), timeout=0.5)
        return
    except asyncio.TimeoutError:
        pass
    if stop_event.is_set():
        return
    await start_fallback_updater_gui()


def start_updater_gui():
    if not use_updater_gui:
        return
    global _windows_updater
    global _linux_stop_event
    global _linux_updater_task

    if is_native_webview_supported():
        _windows_updater = _WindowsUpdater()
        _windows_updater.start()
    else:
        _linux_stop_event = asyncio.Event()
        _linux_updater_task = asyncio.create_task(
            _linux_updater_worker(_linux_stop_event)
        )


async def close_updater_gui(will_exit: bool = False) -> dict[str, str]:
    if not use_updater_gui:
        return {}
    global _windows_updater
    global _linux_stop_event
    global _linux_updater_task

    if is_native_webview_supported():
        updater = _windows_updater
        _windows_updater = None
        if updater is not None:
            await asyncio.to_thread(updater.close)
        return {}

    if _linux_stop_event is not None:
        _linux_stop_event.set()
    task = _linux_updater_task
    _linux_updater_task = None
    _linux_stop_event = None
    if task is not None:
        try:
            await task
        except Exception:
            pass

    if will_exit:
        handoff_port = await stop_fallback_gui()
        if handoff_port is not None:
            return {HANDOFF_PORT_ENV: str(handoff_port)}

    return {}


def parse_url_handler(url: str) -> Optional[list[str]]:
    if os.name == "posix":
        # linux is not secure yet
        return None
    try:
        parsed = urllib.parse.urlparse(url)
        if parsed.scheme != "comtress":
            return None
        
        if parsed.netloc == "open":
            if parsed.path.strip("/") == "game":
                return []
            return None
            
        if parsed.netloc == "connect":
            parts = parsed.path.strip("/").split("/")
            if len(parts) >= 1 and parts[0]:
                host_port = parts[0].split(":")
                host = host_port[0]
                port = host_port[1] if len(host_port) > 1 else None
                password = urllib.parse.unquote(parts[1]) if len(parts) > 1 else None
                
                # DNS name support: allow alphanumeric, dots, and hyphens
                if not re.match(r"^[a-zA-Z0-9.-]+$", host):
                    return None
                
                if port is not None:
                    if not port.isdigit() or not (1 <= int(port) <= 65535):
                        return None
                
                port_str = f":{port}" if port else ""
                opts = ["+connect", f"{host}{port_str}"]
                
                if password:
                    # Sanitize password to prevent engine injection (quotes, newlines, and semicolons)
                    password = password.replace('"', '').replace('\n', '').replace('\r', '').replace(';', '')
                    if password.lstrip().startswith('+') or password.lstrip().startswith('-'):
                        return None
                    opts.extend(["+password", password])
                    
                return opts
    except Exception:
        pass
    return None


async def main():
    opts_idx = (
        sys.argv.index("--opts", 1) if "--opts" in sys.argv[1:] else len(sys.argv)
    )
    launcher_args = sys.argv[1:opts_idx]

    # Handle hidden info flags early before URL registration or self-update
    if "--vulkan-info" in launcher_args:
        logger.setup_silent_logger()
        import json

        from tc2_launcher.hardware import _get_vulkan_info_internal

        is_supported, gpu_info, error_msg = _get_vulkan_info_internal()
        print(
            json.dumps(
                {
                    "is_supported": is_supported,
                    "gpu_info": gpu_info,
                    "error_msg": error_msg,
                }
            )
        )
        return
    if "--dx-info" in launcher_args:
        logger.setup_silent_logger()
        import json

        from tc2_launcher.hardware import get_dx_info

        is_supported, gpu_info, error_msg = get_dx_info()
        print(
            json.dumps(
                {
                    "is_supported": is_supported,
                    "gpu_info": gpu_info,
                    "error_msg": error_msg,
                }
            )
        )
        return

    is_help = "-h" in launcher_args or "--help" in launcher_args
    has_custom_dest = any(
        arg == "--dest" or arg.startswith("--dest=") for arg in launcher_args
    )
    if not is_help and not has_custom_dest:
        logger.setup_logger(default_dest_dir())

    if not is_help:
        register_url_handler()

    url_opts = None
    url_arg_index = -1
    for i, arg in enumerate(sys.argv):
        if arg.startswith("comtress://"):
            url_arg_index = i
            break

    if url_arg_index != -1:
        url_arg = sys.argv.pop(url_arg_index)
        url_opts = parse_url_handler(url_arg)
        if url_opts is not None:
            if "--launch" not in sys.argv:
                sys.argv.append("--launch")

    launch_gui = False
    if len(sys.argv) >= 3 and sys.argv[1] == "--replace":
        launch_gui = len(sys.argv) == 3
        replace_target = sys.argv[2]
        del sys.argv[1:3]

        # Replacement mode after self-update
        try:
            original_path = Path(replace_target).resolve()
            if original_path.exists() and original_path.is_file():
                current_path = Path(sys.argv[0]).resolve()
                # wait for the original process to exit
                time_limit = 5
                success = False
                last_exc = None
                while time_limit > 0:
                    try:
                        # attempt to delete the original file
                        original_path.unlink(missing_ok=True)
                        success = True
                        break
                    except Exception as e:
                        last_exc = e
                        # wait a moment before trying again
                        before = timer()
                        sleep(0.1)
                        time_limit -= timer() - before
                if not success:
                    raise last_exc or Exception("Unknown error deleting original file")
                # replace the original file with the current file
                copyfile(current_path, original_path)
                if os.name == "posix":
                    original_path.chmod(
                        original_path.stat().st_mode
                        | stat.S_IEXEC
                        | stat.S_IXGRP
                        | stat.S_IXOTH
                    )
                logger.info("Self-update applied successfully.")
        except Exception as e:
            logger.error(f"Failed to apply self-update: {e}")
    elif not is_help:
        launch_gui = len(sys.argv) == 1
        should_exit = False
        cleanup_for_exit = True
        try:
            if launch_gui:
                start_updater_gui()

            if not DEV_INSTANCE and await update_self(
                before_restart=lambda: close_updater_gui(will_exit=True)
            ):
                should_exit = True
            cleanup_for_exit = should_exit
        finally:
            await close_updater_gui(will_exit=cleanup_for_exit)

        if should_exit:
            return

        clean_self_update()

    parser = argparse.ArgumentParser(
        description=f"Team Comtress Launcher v{VERSION_STR}"
    )
    parser.add_argument(
        "--vulkan-info",
        action="store_true",
        help=argparse.SUPPRESS,
    )
    parser.add_argument(
        "--dx-info",
        action="store_true",
        help=argparse.SUPPRESS,
    )
    parser.add_argument(
        "--dest",
        default=None,
        help="Destination folder to write data to. Defaults to platform-specific data location",
    )
    parser.add_argument(
        "--no-gui",
        action="store_true",
        help="Skip launching GUI and run in command-line mode only. This is implied if any args are provided.",
    )
    parser.add_argument(
        "--force",
        action="store_true",
        help="Force re-download base archive even if latest is installed",
    )
    parser.add_argument(
        "--launch",
        action="store_true",
        help="Launch the game after ensuring latest archive",
    )
    parser.add_argument(
        "--dedicated",
        action="store_true",
        help="Launch the game as a dedicated server",
    )
    parser.add_argument(
        "--no-update",
        action="store_true",
        help="Skip initial game and dependency updates on boot",
    )
    parser.add_argument(
        "--save-opts",
        action="store_true",
        help="Persist provided launch options as defaults in settings.json",
    )
    parser.add_argument(
        "--opts",
        nargs=argparse.REMAINDER,
        help="User launch options. Use at the very end of the command line, as all remaining arguments are used as launch options.",
    )

    if launch_gui:
        logger.setup_logger(default_dest_dir())
        await start_gui()
        return

    args = parser.parse_args()

    dest_dir = args.dest
    dest = None
    if dest_dir:
        try:
            dest = Path(dest_dir).resolve()
        except Exception as e:
            logger.error(f"Invalid destination path '{dest_dir}': {e}")
            return
        if not dest.exists():
            try:
                dest.mkdir(parents=True, exist_ok=True)
            except Exception as e:
                logger.error(f"Failed to create destination directory '{dest}': {e}")
                return
        elif not dest.is_dir():
            logger.error(f"Destination '{dest}' exists and is not a directory.")
            return
    else:
        dest = default_dest_dir()

    logger.setup_logger(dest)

    if not args.no_update:
        await update_archive(
            dest=dest,
            force=args.force,
            dedicated=args.dedicated,
        )

    # Persistence of options
    if args.save_opts:
        set_launch_options(dest=dest, extra_options=args.opts)

    if args.launch:
        if args.dedicated:
            while True:
                err, _should_print, proc = launch_game(
                    dest=dest, extra_options=args.opts, dedicated=True, url_options=url_opts
                )
                if err:
                    logger.error(err)
                    break

                if not proc:
                    logger.error("Dedicated server process not launched.")
                    break

                exit_code = None
                try:
                    exit_code = proc.wait()
                except Exception as e:
                    logger.error(f"Failed to wait for process: {e}")

                game_dir = get_game_dir(dest)
                update_file = game_dir / "tc2/update.txt"
                needs_update = update_file.exists()

                if not needs_update and exit_code == 0:
                    logger.info("Server stopping...")
                    break

                if needs_update:
                    logger.info(f"Server restarted for update.")
                else:
                    timeout = 10
                    logger.info(
                        f"Server exited with code {exit_code}. Server restart in {timeout} seconds."
                    )
                    await asyncio.sleep(timeout)
                if needs_update:
                    try:
                        update_file.unlink()
                    except Exception as e:
                        logger.error(f"Failed to delete update.txt: {e}")
                    logger.info("Updating...")
                    await update_archive(
                        dest=dest,
                        force=False,
                        dedicated=True,
                    )
        else:
            err, should_print, _proc = launch_game(dest=dest, extra_options=args.opts, url_options=url_opts)
            if err and should_print:
                logger.error(err)


if __name__ == "__main__":
    init_runtime_env()
    multiprocessing.set_start_method("spawn")
    multiprocessing.freeze_support()
    try:
        asyncio.run(main())
    except Exception:
        logger.error(traceback.format_exc())
        sys.exit(1)
