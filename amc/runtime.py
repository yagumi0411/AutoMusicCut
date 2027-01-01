"""本地 Web 服务的单实例启动、查询和停止。"""

import argparse
import errno
import json
import os
import socket
import threading
import time
import uuid
import webbrowser

import uvicorn

DEFAULT_PORT = 8765


def _bind(sock, port, saved):
    # 保持套接字直到交给 Uvicorn，避免先探测后释放的抢占窗口。
    preferred = DEFAULT_PORT if port is None else port
    if port is None:
        try:
            previous = int(saved.read_text("ascii"))
            if 1024 <= previous <= 65535:
                preferred = previous
        except (OSError, ValueError):
            pass
    try:
        sock.bind(("127.0.0.1", preferred))
    except OSError as exc:
        if exc.errno not in (errno.EADDRINUSE, errno.EACCES):
            raise
        if port is not None:
            print(f"  [启动失败] 指定端口 {port} 不可用，请关闭占用程序或使用 --port 0。")
            return False
        sock.bind(("127.0.0.1", 0))
        print(f"  [提示] 端口 {preferred} 不可用，已切换到 {sock.getsockname()[1]}。")
    return True


def _try_lock(handle):
    # 锁随进程退出自动释放。锁文件保留，避免并发启动时锁到不同文件。
    try:
        if os.name == "nt":
            import msvcrt
            msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except (PermissionError, BlockingIOError):
        return False
    return True


def _show(info):
    url = f"http://localhost:{info['port']}"
    print(f"  AutoMusicCut  |  工作区  {url}  |  PID {info['pid']}", flush=True)
    return url


def _show_tasks(info):
    if "tasks" not in info:
        return
    tasks = info["tasks"]
    active = tasks["active"]
    detail = "、".join(f"{name} {count}" for name, count in active.items())
    print(f"运行中 {sum(active.values())} 项" + (f"（{detail}）" if detail else ""))
    if tasks["paused"]:
        print(f"已暂停批量识别 {tasks['paused']} 项，进度已保存。")


def _existing(state, args):
    try:
        info = json.loads(state.read_text(encoding="utf-8"))
        instance = uuid.UUID(info["instance"]).hex
        if not (0 < int(info["port"]) <= 65535 and int(info["pid"]) > 0):
            raise ValueError
    except FileNotFoundError:
        print("AutoMusicCut 正在启动或退出，请稍后重试。")
        return 1
    except (ValueError, KeyError, TypeError, AttributeError):
        print("运行记录损坏，请在原启动窗口按 Ctrl+C 停止服务。")
        return 1

    url = _show(info)
    if args.status:
        _show_tasks(info)
    if not (args.status or args.stop or args.no_browser):
        webbrowser.open(url)
    if args.stop:
        # 只向本次启动的实例发请求，不按 PID 或端口结束进程。
        request = uuid.uuid4().hex
        token = f"{instance}:{request}" if "tasks" in info else instance
        draft = state.with_suffix(f".{request}.tmp")
        draft.write_text(token, encoding="ascii")
        draft.replace(state.with_suffix(".stop"))
        for _ in range(100):
            time.sleep(0.1)
            try:
                current = json.loads(state.read_text(encoding="utf-8"))
            except FileNotFoundError:
                break
            if current["instance"] != instance:
                break
            if current.get("blocked") == request:
                _show_tasks(current)
                print("服务仍在运行。请等待任务完成，或在网页暂停批量识别后再停止。")
                return 1
        else:
            print("尚未确认退出，请稍后再次查询状态。")
            return 1
        print("AutoMusicCut 已停止。")
    return 0


def main(app, directory, *, task_snapshot=None):
    parser = argparse.ArgumentParser(description="AutoMusicCut Web 服务")
    parser.add_argument("--port", type=int, help="指定端口，默认优先使用 8765，0 表示自动分配")
    parser.add_argument("--no-browser", action="store_true", help="不自动打开浏览器")
    actions = parser.add_mutually_exclusive_group()
    actions.add_argument("--status", action="store_true", help="查看当前实例")
    actions.add_argument("--stop", action="store_true", help="停止当前实例")
    args = parser.parse_args()
    if args.port is not None and not 0 <= args.port <= 65535:
        parser.error("端口范围为 0 到 65535")

    directory.mkdir(exist_ok=True)
    state = directory / "server.json"
    stop = state.with_suffix(".stop")
    with (directory / "server.lock").open("a+b") as lock:
        if not _try_lock(lock):
            return _existing(state, args)

        state.unlink(missing_ok=True)
        stop.unlink(missing_ok=True)
        if args.status or args.stop:
            print("AutoMusicCut 未运行。")
            return 0

        instance = uuid.uuid4().hex
        saved = directory / "last-port"

        class LocalServer(uvicorn.Server):
            blocked = None

            def publish(self, tasks):
                info = dict(pid=os.getpid(), port=self.port, instance=instance)
                if tasks is not None:
                    info["tasks"] = tasks
                if self.blocked:
                    info["blocked"] = self.blocked
                temp = state.with_suffix(".tmp")
                temp.write_text(json.dumps(info), encoding="utf-8")
                temp.replace(state)
                self.last_tasks = tasks
                return info

            async def main_loop(self):
                # Uvicorn 成功绑定后才发布地址，兼容 --port 0。
                self.port = self.servers[0].sockets[0].getsockname()[1]
                if args.port is None and self.port != DEFAULT_PORT:
                    try:
                        saved.write_text(str(self.port), encoding="ascii")
                    except OSError:
                        print("  [提示] 无法记录本次端口，下次启动将重新选择。")
                info = self.publish(task_snapshot() if task_snapshot else None)
                print("\n" + "-" * 58)
                print("  服务已启动  |  仅本机访问")
                url = _show(info)
                print("-" * 58)
                print("  请保留此窗口。关闭浏览器后，任务仍会继续。")
                print("  关闭此窗口或按 Ctrl+C 将停止服务，未完成的任务会中断。")
                print("  建议先完成或暂停任务，再使用停止服务脚本。\n", flush=True)
                if not args.no_browser:
                    threading.Thread(target=webbrowser.open, args=(url,), daemon=True).start()
                await super().main_loop()

            async def on_tick(self, counter):
                if counter % 5 == 0:
                    try:
                        token = stop.read_text(encoding="ascii") if stop.exists() else ""
                        target, _, request = token.partition(":")
                        stopping = target == instance and request != self.blocked
                        tasks = task_snapshot(stopping) if task_snapshot else None
                        if stopping and tasks and tasks["active"]:
                            # 只拒绝本次请求，避免任务完成后因残留请求意外退出。
                            self.blocked = request
                            self.publish(tasks)
                            stop.unlink(missing_ok=True)
                        elif stopping:
                            self.should_exit = True
                        elif tasks != self.last_tasks:
                            self.publish(tasks)
                    except (OSError, UnicodeError):
                        # 状态文件短时被占用时，下一轮再刷新。
                        pass
                return await super().on_tick(counter)

        with socket.socket() as sock:
            if not _bind(sock, args.port, saved):
                return 1
            config = uvicorn.Config(app, host="127.0.0.1", port=sock.getsockname()[1],
                                    log_level="warning", access_log=False)
            try:
                LocalServer(config).run(sockets=[sock])
            finally:
                state.unlink(missing_ok=True)
                stop.unlink(missing_ok=True)
                print("  AutoMusicCut 服务已停止。", flush=True)
    return 0
