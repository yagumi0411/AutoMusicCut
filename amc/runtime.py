"""本地 Web 服务的单实例启动、查询和停止。"""

import argparse
import json
import os
import threading
import time
import uuid
import webbrowser

import uvicorn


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
    print(f"AutoMusicCut  PID {info['pid']}  {url}", flush=True)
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
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--no-browser", action="store_true", help="不自动打开浏览器")
    actions = parser.add_mutually_exclusive_group()
    actions.add_argument("--status", action="store_true", help="查看当前实例")
    actions.add_argument("--stop", action="store_true", help="停止当前实例")
    args = parser.parse_args()
    if not 0 <= args.port <= 65535:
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
                info = self.publish(task_snapshot() if task_snapshot else None)
                url = _show(info)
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

        config = uvicorn.Config(app, host="127.0.0.1", port=args.port)
        try:
            LocalServer(config).run()
        finally:
            state.unlink(missing_ok=True)
            stop.unlink(missing_ok=True)
    return 0
