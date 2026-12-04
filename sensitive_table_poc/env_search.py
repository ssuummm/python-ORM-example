""".env 진단: 어느 파이썬으로 실행 중인지, 어느 .env를 읽는지, LakeHouse 접속 정보가 잡히는지 확인한다.

키 값은 출력하지 않고, 있는지와 글자 수만 보여 준다.

[실행] sensitive_table_poc 폴더에서
    python env_search.py

[결과 읽는 법]
    python-dotenv 없음      → 출력된 파이썬 경로로 `"경로" -m pip install python-dotenv`
    .env 파일 있음: False   → .env가 이 파일과 다른 폴더에 있다 (sensitive_table_poc 폴더로 옮긴다)
    .env 안의 이름에 LAKEHOUSE_USER_ID / LAKEHOUSE_TOKEN 없음 → 이름 오타이거나 줄 앞에 #이 남아 있다
    둘 다 있음인데 LakeHouse()가 사번·토큰을 요구 → SDK가 기대하는 변수 이름이 다르다 (SDK 메시지 확인)
"""
import importlib.util
import os
import sys
from pathlib import Path

LAKE_KEYS = ("LAKEHOUSE_USER_ID", "LAKEHOUSE_TOKEN")
HERE = Path(__file__).resolve().parent


def main() -> None:
    print("파이썬:", sys.executable)
    print("lakes(사내 SDK) 설치:", importlib.util.find_spec("lakes") is not None)
    try:
        from dotenv import dotenv_values, load_dotenv
    except ImportError:
        raise SystemExit(f"python-dotenv 없음 → \"{sys.executable}\" -m pip install python-dotenv")

    # crawling.py가 .env를 찾는 위치와 같은 순서로 보여 준다 (분류기 app.py는 이 폴더의 .env만 읽음)
    candidates = [Path.cwd() / ".env", HERE / ".env", HERE.parent / ".env", HERE.parent.parent / ".env",
                  Path.home() / "Desktop" / "lake" / ".env"]
    print("\n[.env 후보]")
    for path in dict.fromkeys(candidates):
        if path.is_file():
            names = list(dotenv_values(path))
            lake = [k for k in LAKE_KEYS if k in names]
            print(f"  {path}\n    있음 · 이름 {len(names)}개 · LakeHouse 키: {', '.join(lake) or '없음'}")
        else:
            print(f"  {path}\n    없음")

    env_path = HERE / ".env"
    print(f"\n[{env_path} 읽기]")
    if not env_path.is_file():
        raise SystemExit("  이 폴더에 .env가 없습니다. 위 후보 중 키가 있는 .env를 이 폴더로 옮겨 주세요.")
    print("  .env 안의 이름:", list(dotenv_values(env_path)))
    load_dotenv(env_path, override=True)        # 이미 빈 값으로 잡힌 환경변수가 있어도 .env 값으로 덮어쓴다
    for name in LAKE_KEYS:
        value = os.environ.get(name) or ""
        print(f"  {name}: {'있음 (' + str(len(value)) + '자)' if value else '없음'}")

    print("\n[LakeHouse 접속 시도]")
    try:
        from lakes.client import LakeHouse
        LakeHouse()
        print("  LakeHouse() 생성 성공")
    except Exception as e:                      # noqa: BLE001
        print(f"  실패: {type(e).__name__}: {e}")


if __name__ == "__main__":
    main()
