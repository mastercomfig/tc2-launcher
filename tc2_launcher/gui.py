import asyncio
import json
import multiprocessing
import os
import random
import socket
import sys
import threading
import traceback
from _thread import interrupt_main
from pathlib import Path
from time import sleep
from timeit import default_timer as timer
from typing import Any, Optional

import webview

from tc2_launcher import logger
from tc2_launcher.env import is_qt_environment
from tc2_launcher.run import (
    change_install_folder,
    default_dest_dir,
    get_game_dir,
    get_launch_options,
    get_prerelease,
    launch_game,
    open_install_folder,
    run_async_thread,
    run_open,
    set_launch_options,
    set_prerelease,
    subscribe_game_version_change,
    update_archive,
    wait_game_exit,
    wait_game_running,
)
from tc2_launcher.utils import DEV_INSTANCE, VERSION_STR, init_runtime_env

HANDOFF_PORT_ENV = "TC2_HANDOFF_PORT"


def is_native_webview_supported() -> bool:
    return os.name == "nt"


using_fallback = False

state = {
    "opts": None,
    "branch": None,
    "version": VERSION_STR,
    "game_version": "",
    "game_version_digest": "",
}


def get_window(idx: int = 0):
    if len(webview.windows) > idx:
        return webview.windows[idx]
    return None


eval_queue: list[str] = []


def evaluate_js_thread(script: str):
    window = get_window()
    if window:
        window.evaluate_js(script)


def send_eval(script: str):
    if using_fallback:
        eval_queue.append(script)
    else:
        threading.Thread(target=evaluate_js_thread, args=(script,)).start()


def get_entrypoint():
    def exists(path):
        path = (Path(__file__).parent / path).resolve()
        if path.exists():
            return path

    queries = ["../gui", "../Resources/gui", "./gui"]

    for query in queries:
        result = exists(query)
        if result:
            return result

    raise Exception("No gui directory found")


class Api:
    async def launch_game_async(self):
        err, _should_print, _proc = launch_game()
        if err:
            send_eval(f"showErrorModal('Error', {json.dumps(err)});")
            send_eval("setLaunchState(0);")
        else:
            await check_launch_game()

    def launch_game(self):
        run_async_thread(self.launch_game_async())

    def set_launch_options(self, options):
        if options and isinstance(options, str):
            options = options.split()
        else:
            options = None
        set_launch_options(extra_options=options)
        opts_str = " ".join(options) if options else ""
        if using_fallback:
            state["opts"] = opts_str
            send_eval("requestStateUpdate();")
        else:
            window = get_window()
            if window:
                window.state.opts = opts_str

    def set_prerelease(self, prerelease: str):
        if isinstance(prerelease, str):
            set_prerelease(prerelease=prerelease)
        else:
            prerelease = ""
        if using_fallback:
            state["branch"] = prerelease
            send_eval("requestStateUpdate();")
        else:
            window = get_window()
            if window:
                window.state.branch = prerelease

    async def check_for_updates_async(self):
        try:
            res = await update_archive()
        except Exception as e:
            logger.error(f"check_for_updates failed: {e}")
            res = 1
        send_eval(f"archiveReady({res});")

    def check_for_updates(self):
        run_async_thread(self.check_for_updates_async())

    async def validate_files_async(self):
        try:
            res = await update_archive(force=True)
        except Exception as e:
            logger.error(f"validate_files failed: {e}")
            res = 1
        send_eval(f"archiveReady({res});")

    def validate_files(self):
        run_async_thread(self.validate_files_async())

    def open_install_folder(self):
        open_install_folder()

    def move_install_folder(self, path: str | None = None):
        try:
            if path is None:
                if using_fallback:
                    return
                window = get_window()
                if not window:
                    return
                result = window.create_file_dialog(webview.FileDialog.FOLDER)
                if not result:
                    return
                path = result[0]
            new_game_dir = Path(path).resolve()
            change_install_folder(new_game_dir)
        except Exception as e:
            logger.error(f"Invalid path: {e}")
            return


DEFAULT_PORT = 48564


def find_available_port(max_attempts: int = 100) -> int | None:
    for port in range(DEFAULT_PORT, DEFAULT_PORT + max_attempts):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            try:
                s.bind(("127.0.0.1", port))
                return port
            except socket.error:
                continue
    return None


async def update_and_notify():
    try:
        launch_state = -1
        send_eval(f"setLaunchState({launch_state});")
        res = await update_archive()
    except Exception as e:
        logger.error(f"update_and_notify failed: {e}")
        res = 1
    send_eval(f"archiveReady({res});")


def on_game_exit():
    send_eval("setLaunchState(0);")
    run_async_thread(update_and_notify())


async def check_launch_game(time_limit: float = 0):
    pid = await wait_game_running(time_limit)
    has_pid = pid is not None
    res = 2 if has_pid else 0
    send_eval(f"setLaunchState({res});")
    if has_pid:
        wait_game_exit(pid, on_game_exit)
        return True
    else:
        return False


has_init = False


def on_loaded():
    global has_init
    if current_entry != "index":
        return

    async def task():
        if not await check_launch_game(-1):
            await update_and_notify()

    run_async_thread(task())

    if has_init and not using_fallback:
        # if we refresh the page, we need a little kick to the state since the page reverted back to initial state
        window = get_window()
        if window:
            for k, v in window.state.items():
                window.state.__setattr__(k, "")
                window.state.__setattr__(k, v)
    has_init = True


entry_parent = get_entrypoint()
current_entry: str | None = None


def close_gui():
    if using_fallback:
        return
    window = get_window()
    if not window:
        return
    window.destroy()


def _start_gui_process(
    entry_name: str = "index",
    close_event: Optional[Any] = None,
    **kwargs,
):
    init_runtime_env()
    if close_event is not None and close_event.is_set():
        return
    try:
        logger.setup_logger(default_dest_dir())
    except Exception:
        pass
    asyncio.run(_start_gui_private(entry_name, close_event=close_event, **kwargs))


def start_gui_separate(entry_name: str = "index", **kwargs):
    close_event = multiprocessing.Event()
    p = multiprocessing.Process(
        target=_start_gui_process, args=(entry_name, close_event), kwargs=kwargs
    )
    p.start()
    return p, close_event


async def start_gui(entry_name: str = "index", **kwargs):
    await _start_gui_private(entry_name, **kwargs)


last_eval_time = None

fallback_keep_alive_thread = None
fallback_runner: Any = None
fallback_port: int | None = None
fallback_opened_browser = False
fallback_client_seen = False


def fallback_keep_alive():
    global last_eval_time
    watch_start_time = timer()
    while True:
        keepalive_time = 10 if last_eval_time is None else 5
        sleep(keepalive_time + random.uniform(-0.5, 0.5))
        if sys.is_finalizing():
            return
        if last_eval_time is not None:
            watch_start_time = last_eval_time
        if timer() - watch_start_time >= keepalive_time:
            if os.name == "nt":
                interrupt_main()
            else:
                os.kill(os.getpid(), 2)
            return


def start_fallback_keep_alive():
    global fallback_keep_alive_thread
    if fallback_keep_alive_thread is not None:
        return
    fallback_keep_alive_thread = threading.Thread(target=fallback_keep_alive)
    fallback_keep_alive_thread.start()


async def _ensure_fallback_server(
    entry_name: str, handoff_port: int | None = None
) -> tuple[bool, bool]:
    global using_fallback
    global current_entry
    global fallback_runner
    global fallback_port
    global fallback_opened_browser
    global fallback_client_seen

    using_fallback = True
    current_entry = entry_name

    if fallback_runner is not None:
        if not fallback_opened_browser and fallback_port is not None:
            address = f"http://localhost:{fallback_port}/entry"
            try:
                run_open(address)
                fallback_opened_browser = True
            except Exception as e:
                logger.error(f"Could not open fallback GUI: {e}")
        return True, False

    import aiohttp.typedefs
    import aiohttp.web

    api = Api()

    @aiohttp.web.middleware
    async def mark_client_seen(
        request: aiohttp.web.Request, handler: aiohttp.typedefs.Handler
    ):
        global fallback_client_seen
        fallback_client_seen = True
        return await handler(request)

    app = aiohttp.web.Application(middlewares=[mark_client_seen])

    async def index(r: aiohttp.web.Request):
        target_name = current_entry or "index"
        return aiohttp.web.FileResponse(
            entry_parent / f"{target_name}.html",
            headers={
                "Cache-Control": "no-store, no-cache, must-revalidate",
                "Pragma": "no-cache",
            },
        )

    app.add_routes([aiohttp.web.get("/entry", index)])

    async def updater_status_handler(r: aiohttp.web.Request):
        status = "ready" if current_entry == "index" else "updating"
        headers = {"Connection": "close"} if status != "ready" else None
        return aiohttp.web.json_response({"status": status}, headers=headers)

    app.add_routes([aiohttp.web.post("/api/updater_status", updater_status_handler)])

    async def state_handler(r: aiohttp.web.Request):
        update = await r.text()
        if not update:
            on_loaded()
        return aiohttp.web.json_response(state)

    app.add_routes([aiohttp.web.post("/api/state", state_handler)])

    async def eval_handler(r: aiohttp.web.Request):
        global last_eval_time
        last_eval_time = timer()
        to_send = []
        while eval_queue:
            to_send.append(eval_queue.pop())
        return aiohttp.web.json_response(to_send)

    app.add_routes([aiohttp.web.post("/api/eval", eval_handler)])

    async def move_install_folder_handler(r: aiohttp.web.Request):
        path = await r.text()
        loop = asyncio.get_event_loop()
        if path:
            await loop.run_in_executor(None, api.move_install_folder, path)
        else:
            await loop.run_in_executor(None, api.move_install_folder)
        return aiohttp.web.Response()

    app.add_routes(
        [aiohttp.web.post("/api/move_install_folder", move_install_folder_handler)]
    )

    async def get_install_folder_handler(r: aiohttp.web.Request):
        path = str(get_game_dir())
        return aiohttp.web.json_response({"path": path})

    app.add_routes(
        [aiohttp.web.post("/api/get_install_folder", get_install_folder_handler)]
    )

    class ApiCallbackHandler:
        def __init__(self, func, param=False):
            self.func = func
            self.param = param

        async def __call__(self, r: aiohttp.web.Request):
            if self.param:
                arg = await r.text()
                if asyncio.iscoroutinefunction(self.func):
                    await self.func(arg)
                else:
                    self.func(arg)
            else:
                if asyncio.iscoroutinefunction(self.func):
                    await self.func()
                else:
                    self.func()
            return aiohttp.web.Response()

    class ApiCallbackWithParamHandler(ApiCallbackHandler):
        def __init__(self, func):
            super().__init__(func, param=True)

    app.add_routes(
        [
            aiohttp.web.post(
                "/api/launch_game",
                ApiCallbackHandler(api.launch_game_async),
            ),
            aiohttp.web.post(
                "/api/set_launch_options",
                ApiCallbackWithParamHandler(api.set_launch_options),
            ),
            aiohttp.web.post(
                "/api/set_prerelease",
                ApiCallbackWithParamHandler(api.set_prerelease),
            ),
            aiohttp.web.post(
                "/api/check_for_updates",
                ApiCallbackHandler(api.check_for_updates_async),
            ),
            aiohttp.web.post(
                "/api/validate_files",
                ApiCallbackHandler(api.validate_files_async),
            ),
            aiohttp.web.post(
                "/api/open_install_folder",
                ApiCallbackHandler(api.open_install_folder),
            ),
            aiohttp.web.static("/", entry_parent),
        ]
    )

    runner = aiohttp.web.AppRunner(app, shutdown_timeout=1.0)
    await runner.setup()

    bound_port: int | None = None
    reused_handoff = False

    if handoff_port is not None:
        site = aiohttp.web.TCPSite(
            runner, "localhost", handoff_port, reuse_address=True
        )
        try:
            await site.start()
            bound_port = handoff_port
            reused_handoff = True
        except OSError:
            try:
                await site.stop()
            except Exception:
                pass

    if bound_port is None:
        start_port = find_available_port() or DEFAULT_PORT
        candidates = [start_port] + [
            p for p in range(DEFAULT_PORT, DEFAULT_PORT + 100) if p != start_port
        ]
        for candidate in candidates:
            site = aiohttp.web.TCPSite(
                runner, "localhost", candidate, reuse_address=True
            )
            try:
                await site.start()
                bound_port = candidate
                break
            except OSError:
                try:
                    await site.stop()
                except Exception:
                    pass

    if bound_port is None:
        await runner.cleanup()
        raise RuntimeError("Could not bind any local port for fallback GUI")

    fallback_runner = runner
    fallback_port = bound_port
    fallback_client_seen = False

    address = f"http://localhost:{bound_port}/entry"
    if reused_handoff:
        fallback_opened_browser = True
        logger.info(f"Fallback GUI handed off at {address}")
    else:
        try:
            run_open(address)
            fallback_opened_browser = True
        except Exception as e:
            logger.error(f"Could not open fallback GUI: {e}")
        logger.info(f"Fallback GUI available at {address}")

    return True, reused_handoff


async def start_fallback_updater_gui() -> bool:
    try:
        ok, _ = await _ensure_fallback_server("update")
        return ok
    except Exception as e:
        logger.error(f"Could not start fallback updater GUI: {e}")
        return False


async def stop_fallback_gui() -> int | None:
    global fallback_runner
    global fallback_port
    global fallback_opened_browser
    global fallback_client_seen

    port = fallback_port if fallback_opened_browser else None
    runner = fallback_runner
    fallback_runner = None
    fallback_port = None
    fallback_opened_browser = False
    fallback_client_seen = False

    if runner is not None:
        try:
            await runner.cleanup()
        except Exception as e:
            logger.error(f"Error stopping fallback GUI: {e}")

    return port


async def start_fallback_gui(entry: str, extra_options: str, branch: str):
    global last_eval_time
    # init state before exposing "index" so immediate handoff requests read populated state
    state["opts"] = extra_options
    state["branch"] = branch

    handoff_port: int | None = None
    handoff_env = os.environ.pop(HANDOFF_PORT_ENV, None)
    if handoff_env and handoff_env.isdigit():
        handoff_port = int(handoff_env)

    entry_name = Path(entry).stem
    try:
        ok, reused_handoff = await _ensure_fallback_server(
            entry_name, handoff_port=handoff_port
        )
        if not ok:
            return

        last_eval_time = None
        start_fallback_keep_alive()

        verify_task = None
        if reused_handoff and fallback_port is not None:
            address = f"http://localhost:{fallback_port}/entry"

            async def _verify_handoff():
                await asyncio.sleep(3.0)
                if not fallback_client_seen and fallback_runner is not None:
                    logger.info(
                        f"Handoff tab did not reconnect, opening fallback GUI at {address}"
                    )
                    try:
                        run_open(address)
                    except Exception as e:
                        logger.error(f"Could not open fallback GUI: {e}")

            verify_task = asyncio.create_task(_verify_handoff())

        try:
            while True:
                await asyncio.sleep(3600)
        except asyncio.CancelledError:
            pass
        finally:
            if verify_task is not None:
                verify_task.cancel()
            await stop_fallback_gui()
        logger.info("Exiting fallback GUI")
        remaining_threads = ""
        for thread in threading.enumerate():
            if thread.name != "MainThread" and not thread.name.startswith("asyncio_"):
                remaining_threads += f"\t{thread.name}\n"
        if remaining_threads:
            remaining_threads = "Waiting on remaining threads:\n" + remaining_threads
            logger.warning(remaining_threads)
    except Exception as e:
        logger.error(f"Could not start fallback GUI: {e}")


async def fallback_gui_main(entry: str, extra_options: str, branch: str):
    global using_fallback
    using_fallback = True
    await start_fallback_gui(entry, extra_options, branch)


async def _start_gui_private(
    entry_name: str = "index",
    close_event: Optional[Any] = None,
    **kwargs,
):
    global current_entry
    global using_fallback

    is_update_entry = entry_name == "update"
    if is_update_entry:
        extra_options_str = ""
        branch = ""
    else:
        extra_options = get_launch_options()
        extra_options_str = " ".join(extra_options)
        branch = get_prerelease()

    entry = str(entry_parent / f"{entry_name}.html")
    current_entry = entry_name

    if close_event is not None and close_event.is_set():
        return

    supported_os = is_native_webview_supported()
    if supported_os:
        width = 800
        height = 600
        min_size = (640, 360)

        if is_update_entry:
            width = 400
            height = 533
            min_size = (400, 533)

        window = webview.create_window(
            "Team Comtress Launcher",
            entry,
            js_api=None if is_update_entry else Api(),
            min_size=min_size,
            width=width,
            height=height,
            background_color="#212121",
            **kwargs,
        )

        if not window:
            logger.error("Failed to create webview window.")
    else:
        window = None
        using_fallback = True

    def subscribe_game_version():
        def on_game_version_change(tag, digest):
            game_version = tag if tag is not None else ""
            game_version_digest = digest if digest is not None else ""
            if using_fallback:
                state["game_version"] = game_version
                state["game_version_digest"] = game_version_digest
                send_eval("requestStateUpdate();")
            elif window:
                window.state.game_version = game_version
                window.state.game_version_digest = game_version_digest

        subscribe_game_version_change(on_game_version_change)

    if window:
        if not is_update_entry:
            window.state.opts = extra_options_str
            window.state.branch = branch
            window.state.version = VERSION_STR
            # state needs empty init
            window.state.game_version = ""
            window.state.game_version_digest = ""
            window.events.loaded += on_loaded

            # then subscribe
            subscribe_game_version()

        window_exited = threading.Event()
        if close_event is not None:

            def watch_close():
                close_event.wait()
                if not window:
                    return
                if window_exited.is_set():
                    return
                if window.events.shown.wait(0.5):
                    try:
                        window.hide()
                    except Exception:
                        pass
                if window.events.loaded.wait(1.0):
                    try:
                        close_gui()
                    except Exception:
                        pass
                    if not window_exited.wait(1.5):
                        os._exit(0)
                else:
                    os._exit(0)

            threading.Thread(target=watch_close, daemon=True).start()

        try:
            gui = None
            if os.name == "posix":
                gui_pref = os.getenv("PYWEBVIEW_GUI")
                if not gui_pref or gui_pref == "qt":
                    gui = "gtk"
            webview.start(
                icon=str(entry_parent / "favicon.ico"),
                gui=gui,
                debug=DEV_INSTANCE and not is_update_entry,
                http_port=find_available_port(),
            )
        except Exception:
            logger.error("Failed to start webview window.")
            logger.error(traceback.format_exc())
            window = None
        finally:
            window_exited.set()
    elif not is_update_entry:
        using_fallback = True
        subscribe_game_version()

    if is_update_entry:
        return

    if not window:
        await fallback_gui_main(entry, extra_options_str, branch)
