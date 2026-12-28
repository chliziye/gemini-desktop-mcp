"""Local interactive recovery only. Not an MCP tool. Never submits a prompt."""
import sys
from pathlib import Path


def main():
    if len(sys.argv) != 1 or not (sys.stdin.isatty() and sys.stdout.isatty()):
        raise SystemExit('仅允许用户在本机交互式终端中确认。')
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    from server import ledger, invoke
    with ledger.locked():
        status = ledger.budget()
        if not status['blocked']:
            print('未熔断，无需解除。')
            return
        print('当前暂停原因：', status['block_reason'])
        print('请先在 Gemini 中处理验证、限流或错误，确认上次任务已停止且不会重复提交。')
        print('如果平台仍限制使用，请勿恢复。解除不会重置额度、缩短冷却或补发请求。')
        if input('已人工核对并允许后续新任务时，输入 RESUME 确认：') != 'RESUME':
            raise SystemExit('已取消，保持暂停。')
        health = invoke('health')
        if not all(health.get(k) is True for k in ('ok','ax','running','ready')):
            raise SystemExit('Gemini 未就绪，保持暂停。')
        ledger.resume()
        print('已解除本机暂停。新请求仍须满足原有冷却和滚动预算。')


if __name__ == '__main__':
    try:
        main()
    except (RuntimeError, EOFError, KeyboardInterrupt) as error:
        raise SystemExit('未完成解除，请自行检查本机状态：' + str(error)) from None
