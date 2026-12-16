# 고위험 데이터 분류기 — 보고 시연용 (poc_show 브랜치)

실제 분류 로직(키워드 매칭 · LLM 호출 · Data Lake 조회) 없이, **미리 수행해 둔 결과를 그대로 보여 주는 정적 화면**입니다.
화면 디자인은 main 브랜치의 Gradio UI(STEP 0 → 3)와 같습니다.

- 서버·LLM·Data Lake 연결이 없으므로 화면 전환과 실행 결과 표시가 즉시 됩니다.
- 화면은 HTML 파일 1개(`show/index.html`)이며, 키워드 · 프롬프트 · 수행 결과가 그 안에 고정되어 들어갑니다.
- 키워드 · 프롬프트 편집과 저장은 **화면에만** 반영됩니다. 새로고침하면 처음 상태로 돌아갑니다.
- STEP 0의 스키마별 테이블 수는 고정값입니다 (scm 151 · mes 2,481 · cim 171 · erp 46 · mmd 375 · pis 28).
- STEP 3에서 `▶ 실행`을 누르면 `scm 수행 결과` · `mes 수행 결과` 탭에 결과가 바로 나타납니다.

## 폴더 구성

| 경로 | 내용 |
|---|---|
| `build_show.py` | 로컬 txt/md 파일을 읽어 `show/index.html`을 만드는 스크립트 |
| `show/template.html` | 화면 틀 (HTML · CSS · JS). 데이터 자리는 `__DEMO_DATA__` |
| `show/preview_sample.html` | 가짜 샘플 데이터로 만든 미리보기 (디자인 확인용) |
| `sample/` | 가짜 샘플 입력 파일 (실데이터 아님) |
| `prompts/` | 프롬프트 편집 탭에 보일 프롬프트 (`system_prompt.md`, `tag_prompt.md`) |

## 시연 화면 만들기 (로컬)

1. `sensitive_table_poc/data/` 폴더에 아래 파일을 둡니다. (git에는 올라가지 않습니다)
   - `keywords.txt`, `keywords_core_tech.txt`
   - `scm_test_result.txt`, `mes_test_result.txt` — 탭 구분, 결과 엑셀 `result` 시트와 같은 열
2. 프롬프트를 바꿔서 보여 주려면 `prompts/`의 두 파일을 교체합니다. 이전 버전도 보여 주려면 `prompts/backup/`에 넣습니다.
3. 실행합니다.
   ```bash
   cd sensitive_table_poc
   pip install pandas
   python build_show.py
   ```
4. 만들어진 `show/index.html`을 브라우저로 엽니다 (더블클릭). 서버가 필요하면 `python -m http.server`로 띄워도 됩니다.

샘플로 먼저 확인하려면 `python build_show.py --data sample` 을 실행합니다.

## 수행 결과 파일의 열

`schema, table_name, table_korean_name, decision, decision_reason, sensitive_columns, row_conditions, matched_keywords,
high_risk_tag, high_risk_tag_reason, confidence, needs_review, review_reason, error`

- 국가핵심기술 분기 결과(매칭 키워드 1개 = 1행, `matched_keyword` · `L1`~`L4` 열)도 그대로 넣으면 테이블별로 합쳐서 보여 줍니다.
- `locked`(잠금여부) · `source_table`(원천테이블) 열이 있으면 잠금 아이콘과 상세 패널의 원천에 표시됩니다. 없으면 빈 값입니다.
- 없는 열은 빈 값으로 보이며, `build_show.py` 실행 시 어떤 열이 없는지 알려 줍니다.
- 결과 탭을 바꾸려면 `build_show.py` 위쪽의 `RESULT_FILES`를 고칩니다.
