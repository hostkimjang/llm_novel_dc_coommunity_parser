"""
expert_main과 별도 프로세스에서 대시보드 서버를 실행한다.

사용법:
    python tools/dashboard_server.py                    # 127.0.0.1:8080
    python tools/dashboard_server.py --port 8081
    python tools/dashboard_server.py --host 0.0.0.0 --port 8080

동작:
서버를 시작하면 /api/runs에서 저장된 실행 이력을 바로 조회할 수 있다.
expert_main은 /api/health로 이 서버를 확인한 뒤 POST /api/ingest로 이벤트를 보낸다.
expert_main이 종료돼도 서버는 계속 동작한다. 다음 실행의 batch_start 이벤트를
받으면 상태를 초기화한다.
expert_main이 DASHBOARD_PORT를 기준으로 서버를 찾으므로 지정한 포트가
사용 중이면 다른 포트를 시도하지 않고 바로 종료한다.

환경 변수:
- DASHBOARD_PORT는 기본 포트(8080)를 지정한다. expert_main의 감지 주소와 맞춘다.
- DASHBOARD_INGEST_TOKEN을 지정하면 /api/ingest에 X-Ingest-Token 헤더가 필요하다.
  expert_main도 같은 환경 변수를 읽어 자동으로 헤더를 붙인다.
"""

from __future__ import annotations

import argparse
import os
import socket
import sys
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(_REPO_ROOT))
sys.path.insert(0, str(_REPO_ROOT / "src"))

# /api/health가 standalone=True로 응답하려면 server.py를 불러오기 전에 설정해야 한다.
os.environ["DASHBOARD_STANDALONE"] = "1"


def _port_available(host: str, port: int) -> bool:
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        s.bind((host, port))
        return True
    except OSError:
        return False
    finally:
        s.close()


def main() -> int:
    parser = argparse.ArgumentParser(description="Expert Pipeline standalone dashboard")
    parser.add_argument(
        "--host",
        default="127.0.0.1",
        help="바인드 주소 (기본 127.0.0.1; LAN 노출 시 0.0.0.0 + DASHBOARD_INGEST_TOKEN 권장)",
    )
    parser.add_argument(
        "--port",
        type=int,
        default=int(os.environ.get("DASHBOARD_PORT", "8080")),
        help="포트 (기본: DASHBOARD_PORT env 또는 8080)",
    )
    parser.add_argument("--output-root", type=Path, help="실행 결과와 매니페스트를 읽는 디렉터리")
    parser.add_argument("--log-root", type=Path, help="실행 로그를 읽는 디렉터리")
    args = parser.parse_args()

    if not _port_available(args.host, args.port):
        print(
            f"[dashboard_server] [오류] 포트 사용 중: {args.host}:{args.port}\n"
            f"  다른 포트로 띄우려면: python tools/dashboard_server.py --port <PORT>\n"
            f"  expert_main이 감지하게 하려면 같은 값으로 DASHBOARD_PORT=<PORT> "
            f"(또는 DASHBOARD_URL=http://127.0.0.1:<PORT>)를 expert_main 쪽에 설정하세요.",
            file=sys.stderr,
            flush=True,
        )
        return 1

    if args.host not in {"127.0.0.1", "localhost"} and not os.environ.get("DASHBOARD_INGEST_TOKEN", "").strip():
        print(
            "[dashboard_server] [경고] 외부 연결을 허용했지만 DASHBOARD_INGEST_TOKEN이 없습니다 — "
            "/api/ingest 가 네트워크에 노출됩니다. 토큰 설정을 권장합니다.",
            file=sys.stderr,
            flush=True,
        )

    from llm_batch.monitor.server import app, configure_disk_roots  # noqa: E402
    import uvicorn

    try:
        configure_disk_roots(output_root=args.output_root, log_root=args.log_root)
    except (OSError, ValueError) as exc:
        parser.error(str(exc))

    print(
        f"[dashboard_server] Standalone dashboard: http://127.0.0.1:{args.port} "
        f"(bind={args.host}, ingest_token={'on' if os.environ.get('DASHBOARD_INGEST_TOKEN') else 'off'})",
        file=sys.stderr,
        flush=True,
    )
    uvicorn.run(app, host=args.host, port=args.port, log_level="warning", access_log=False)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
