# 고위험 데이터 분류기

전사·시스템별 고위험 키워드를 기준으로, Data Lake 테이블 메타데이터(테이블/컬럼명·설명, 표준 용어, 대표 값)에
민감 데이터가 있는지 LLM으로 판단하고, 민감 테이블에는 고위험 유형(재무성과·영업기밀·사업계획·기술노하우·전략제품)을 붙인다.
설계 배경은 [`docs/DESIGN.md`](docs/DESIGN.md) 참고.

## 구조
```
app.py                      실행 진입점 (python app.py → 로컬 UI) + 파이프라인 run()
ui.py                       Gradio UI: 0 분석 설정 · 1 키워드 관리 · 2 프롬프트 편집 · 3 실행 · 결과
crawling.py                 Data Lake 카탈로그 크롤러 (컬럼정보 + 대표 값, 주소는 .env의 LAKE_BASE_URL)
                            파티션 조건 필수 테이블은 $PARTITIONS의 처음~마지막 값으로 WHERE를 붙여 자동 재조회
datalake_crawling_withpartition.py  partition_tables.txt에 적은 파티션 테이블만 대표 값 재수집
src/
  config.py                 설정 (환경변수 + UI에서 고른 모델·추론 정도)
  models.py                 입력·LLM 출력·최종 결과 스키마 (pydantic)
  loader.py                 keywords.txt, keywords_core_tech.txt, 크롤링 결과 txt(한글 열 이름) 읽기
  core_tech.py              국가핵심기술(HBM) 제품 포함 테이블 탐지 (사내 Data Lake SDK, O 분기 전용)
  preprocess.py             키워드 사전 매칭, LLM 입력 만들기, 컬럼 분할
  prompt.py                 프롬프트 조립
  prompts/system_prompt.md  민감 판정 프롬프트
  prompts/user_prompt.md    테이블별 사용자 프롬프트 틀
  prompts/tag_prompt.md     고위험 유형 태그 프롬프트
  llm_client.py             openai(OpenAI 호환 Gateway) / anthropic / mock
  parser.py                 응답 JSON 추출·검증
  classifier.py             테이블 1건 처리 (재시도 포함)
  postprocess.py            병합·환각 제거·row 조건 검증·검토 대상 판정
  tagger.py                 민감 테이블의 고위험 유형 태그 (X: LLM 5개 유형 / O: 국가핵심기술_{L1} 규칙)
  writer.py                 results.jsonl / result_MMDDHHMM.xlsx 저장
```

## 실행
```bash
pip install -r requirements.txt

# LLM 연결 정보는 .env 파일에 적는다 (코드·UI에 넣지 않고, git에도 올리지 않는다)
copy .env.example .env      # macOS·Linux: cp .env.example .env  → 파일을 열어 실제 값 입력

python app.py        # 브라우저에 UI가 열린다
```

`.env` 항목 (같은 이름의 PC 환경변수보다 `.env` 값이 우선, UI에서 고른 모델·추론 정도가 가장 우선)

| 항목 | 기본값 | 설명 |
|---|---|---|
| LLM_BASE_URL, LLM_API_KEY | - | **필수.** 없으면 실행하지 않는다 |
| LLM_PROVIDER | mock | mock / openai / anthropic (mock은 LLM 없이 흐름만 점검) |
| LLM_MODEL | - | 기본 모델 (UI에서 선택 가능) |
| LLM_TIMEOUT_SEC | 120 | LLM 응답 대기 시간(초) |
| LLM_JSON_MODE | true | Gateway가 `response_format` 미지원이면 false |

## 입력 (data/ 폴더, git에 올리지 않음)
- `data/keywords.txt`: sys_cd, keyword, description, equivalent_terms(| 구분), source, source_detail, history (탭 구분)
- `data/keywords_core_tech.txt` (국가핵심기술 탐지 O일 때만): L1, L2, L3, L4, L5_keyword, equivalent_terms(| 구분),
  source, source_detail, history (탭 구분)
- `data/datalake_crawling_result_{스키마}.txt`: 시스템코드, 스키마, 테이블명(물리), 테이블한글명, 원천테이블, 잠금여부, 설명,
  컬럼, 컬럼설명, 동치컬럼, 표준용어, 표준용어내용, 데이터타입, 샘플값(| 구분), 샘플산출방법 (탭 구분)

## 출력 (output/ 폴더, git에 올리지 않음)
- `output/results.jsonl`: 테이블별 상세 결과
- `output/result_MMDDHHMM.xlsx`: 검토용 엑셀 (UI에서 다운로드)
  - 국가핵심기술 탐지 X: `result` 시트 = 테이블 1건 1행
  - 국가핵심기술 탐지 O: `result` 시트 = 매칭 키워드 1개 1행(L1~L4 포함) + `국가핵심기술_탐지` 시트(테이블별 탐지 결과)
    + `에러_로그` 시트(탐지 조회 실패 · 민감 판정 에러)
  - `sensitive_columns`: 민감 컬럼 + 행 조건의 기준 컬럼 + 행 조건 안에 쓰인 다른 컬럼

## 판단 대상 컬럼
- 잠금여부 N인데 샘플값이 하나도 없는 컬럼은 데이터가 적재되지 않은 컬럼으로 보고 판단에서 뺀다
  (키워드 매칭 · LLM 입력 · 후처리 검증 모두 제외, 뺀 컬럼은 results.jsonl의 `meta.dropped_columns`)
- 남는 컬럼이 없으면 LLM을 부르지 않고 비민감으로 처리한다
- 잠금여부 Y(권한 없음) 테이블은 모든 컬럼을 그대로 판단한다

## 국가핵심기술 탐지 (STEP 0에서 O 선택)
1. HBM 제품 ID 목록을 한 번 조회 (`src/core_tech.py`의 `HBM_PROD_QUERY`)
2. 크롤링 결과에서 컬럼명에 `prod_id`가 들어간 컬럼을 찾고, 그 값에 HBM 제품 ID가 있는지 테이블마다 조회 (LIMIT 1)
3. 포함된 테이블만 민감 판정 (키워드 = keywords.txt의 sys_cd `*` + keywords_core_tech.txt, 프롬프트는 동일)
4. 고위험 태그는 LLM 없이 매칭된 국가핵심기술 키워드의 L1 → `국가핵심기술_{L1}`
   (국가핵심기술 키워드 없이 일반 키워드로만 민감이면 X와 같이 LLM 5개 유형 태깅)
- 잠금 테이블은 조회하지 않고, 조회에 실패한 테이블은 판정하지 않고 `에러_로그` 시트에 남긴다
- 사내 Data Lake SDK(`lakes`)가 설치된 PC에서만 실행할 수 있다
