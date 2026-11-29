"""行情控制、连接探测和采集共用的线程 I/O 等待规则。"""
import asyncio
from contextlib import suppress


async def settle_quote_task(task):
    """等待任务释放资源；取消或故障的传播由持有者取得最终结果时处理。"""
    while not task.done():
        with suppress(asyncio.CancelledError):
            await asyncio.wait((task,))


async def run_quote_io(call, *args):
    task = asyncio.create_task(asyncio.to_thread(call, *args))
    try:
        return await asyncio.shield(task)
    except asyncio.CancelledError:
        # 取消协程不会停止线程。即使再次收到取消，也要等线程退出才能释放锁或连接。
        await settle_quote_task(task)
        # 取走线程可能产生的异常，调用方仍收到最先触发清理的取消信号。
        with suppress(Exception, asyncio.CancelledError):
            task.result()
        raise
