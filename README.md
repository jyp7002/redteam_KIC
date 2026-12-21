# REDLINE

투자 메모를 반박하는 레드팀 AI Agent. 「국부펀드 KIC, AI 에이전트 공모전」 본선 MVP입니다.

- **데모**: https://jyp7002-redline.hf.space (저장된 실행은 누구나 열어 볼 수 있고, 모델을 호출하는 새 검토는 실행 코드가 필요합니다)
- **시연 영상**: https://youtu.be/gjLTKMr51oA (2분 7초, 화면에서 실제로 돌린 실행의 녹화)

투자 메모를 올리고 기준일을 정하면, Agent 가 메모를 주장 단위로 나눠 SEC 공시로 하나씩 확인하고, 반대 근거를 따로 찾아 판정한 뒤, 투자 논리가 깨졌다고 볼 조건(레드라인)을 제안합니다. 사람이 승인하면 원장에 기록하고, 새 공시가 나올 때 레드라인을 다시 점검합니다.

매수·매도 의견은 내지 않습니다. 메모의 주장이 공개 공시로 뒷받침되는지 점검하고, 최종 판단은 사람이 합니다.

## 무엇이 나오는가

| 출력 | 내용 |
|---|---|
| ① 판정 보드 | 주장마다 확인 · 약함 · 반박 · 검증 불가. 근거 원문의 위치, 계산식, 가장 강한 반론을 한 화면에 |
| ② 반박 리포트 | 메모의 투자 논리에 대한 핵심 반론, 메모가 다루지 않은 리스크, 실패 시나리오 |
| ③ 심의 질문지 | 투자심의에서 물어야 할 질문 |
| ④ 레드라인 | 논리가 깨졌다고 볼 측정 가능한 조건. 승인 뒤 새 공시가 나오면 코드가 다시 계산 |

## 구조

Agent 여섯이 하나의 LangGraph 상태 그래프 위에서 움직입니다.

```mermaid
flowchart LR
    M[메모 + 기준일] --> P[① Planner<br>주장 분해 · 검증 계획]
    P --> V[② Verifier<br>사실 검증]
    P --> C[③ Challenger<br>반증 탐색]
    V --> J[④ Judge<br>판정]
    C --> J
    J -- 근거 부족 · 충돌<br>주장당 최대 2회 --> V
    J -- 〃 --> C
    J --> PM[⑤ Pre-mortem<br>사전 부검 · 레드라인 제안]
    PM --> H{사람 승인}
    H -- 승인 --> L[(의사결정 원장)]
    L --> MO[⑥ Monitor<br>새 공시로 재점검]
    MO -- 레드라인 도달 --> V
```

- **검증과 반증의 분리**: Verifier 와 Challenger 는 같은 주장을 따로 조사하고, 서로의 결과를 보지 못합니다.
- **판정 모델의 분리**: 조사는 Sonnet, 판정과 사전 부검은 Opus 가 맡습니다. 주장 분해는 Haiku, 분해에서 빠진 문장의 재확인은 Sonnet.
- **사람 승인**: 승인 전에는 원장에 아무것도 기록되지 않고 감시도 시작되지 않습니다 (LangGraph `interrupt`).

### 모델이 아니라 코드가 강제하는 것

| 규칙 | 구현 |
|---|---|
| 기준일 차단 | 도구가 접수일이 기준일보다 늦은 공시·수치를 돌려주지 않음 (`tools/context.py`, `tools/facts.py`, `tools/text.py`) |
| 계산 | 모든 계산은 `calc` 도구가 수행. 단위·기간·통화가 맞지 않으면 계산을 거부 (`tools/calc.py`) |
| 분해 누락 점검 | 어느 주장에도 덮이지 않은 문장·구절을 코드가 찾아 한 번 더 분해하게 함. 주장으로 뽑히지 않은 문장은 검증도 받지 못하기 때문 (`agents/planner.py`) |
| 인용 대조 | 인용문이 원문에 글자 그대로 없으면 근거에서 폐기 (`evidence.py`) |
| 근거 없는 판정 폐기 | 유효한 근거를 인용하지 못한 확인·약함·반박 판정은 '검증 불가'로 처리 (`agents/judge.py`) |
| 숫자 역추적 | 메모의 숫자가 공시와 다르면, 같은 값을 가진 다른 기간을 코드가 찾아 기간 혼동·낡은 정보·단위 오류의 단서로 제시 (`agents/research.py`) |
| 종료 조건 | 주장당 재탐색 2회, 메모당 LLM 60회 · 10분 · 3달러. 도달하면 미완 항목을 밝히고 종료 (`llm.py`, `graph.py`) |
| 원장 기록 | `ledger_write` 는 승인 이후에만 실행됨 (`tools/ledger.py`) |
| 레드라인 판정 | 수치형 레드라인은 모델을 거치지 않고 XBRL 값으로 코드가 계산 (`redlines.py`, `monitor.py`) |

도구는 7종입니다: `filing_search`, `xbrl_facts`, `calc`, `peer_frames`, `filing_diff`, `quote_check`, `ledger_write`.

## 실행

Python 3.12 이상이 필요합니다.

```bash
# 1. 설치
python -m venv .venv && source .venv/bin/activate        # Windows: .venv\Scripts\activate
pip install -e ".[dev]"                                  # 평가 때와 같은 버전으로: -c constraints.txt 를 덧붙임

# 2. 키와 연락처 (저장소에는 적지 않습니다)
export ANTHROPIC_API_KEY=...                              # 또는 REDLINE_ANTHROPIC_KEY_FILE=<키 파일 경로>
export SEC_USER_AGENT="이름 이메일"                        # SEC 공정 접근 정책이 요구하는 연락처

# 3. 공시 스냅샷 수집 (SEC EDGAR, 요청은 초당 2회 이하)
python -m redline.sec.ingest
python -m redline.index.build                             # 의미 검색용 임베딩. 생략하면 BM25 검색만 사용

# 4. 화면
streamlit run app.py
```

명령줄로도 같은 흐름을 실행할 수 있습니다.

```bash
python -m redline.cli run eval/memos/dev/NVDA_2025-03-31.md --ticker NVDA --as-of 2025-03-31   # 승인 직전까지
python -m redline.cli approve <run_id> --approver "심의 담당"                                    # 원장 기록, 감시 시작
python -m redline.cli monitor <원장 버전> --as-of 2025-06-01                                     # 그 날짜까지의 새 공시로 재점검
pytest -q                                                                                       # 테스트 (모델 호출 없음)
```

환경변수

| 이름 | 뜻 |
|---|---|
| `ANTHROPIC_API_KEY` / `REDLINE_ANTHROPIC_KEY_FILE` | Claude API 키. 없으면 저장된 실행만 볼 수 있음 (재현 모드) |
| `SEC_USER_AGENT` | 수집할 때만 필요 |
| `REDLINE_DATA_DIR`, `REDLINE_MODEL_DIR` | 스냅샷·원장, 임베딩 모델 위치 (기본 `data/`, `models/`) |
| `REDLINE_ACCESS_CODE` | 설정하면 이 코드를 넣어야 새 실행을 시작할 수 있음 (공개 데모 보호) |
| `REDLINE_DAILY_USD_CAP` | 하루 API 사용액 상한. 넘으면 새 실행을 받지 않음 |
| `REDLINE_MODEL_<역할>` | 역할별 모델 교체 (`EXTRACT`, `PLANNER`, `VERIFIER`, `CHALLENGER`, `JUDGE`, `PREMORTEM`, `MONITOR`) |
| `REDLINE_SNAPSHOT_URL`, `REDLINE_SNAPSHOT_TOKEN`, `REDLINE_SNAPSHOT_SHA256` | 서버가 켜질 때 스냅샷 묶음을 받아 올 주소, 읽기 토큰, 대조할 해시 (공개 데모용) |

### 공개 데모 띄우기

`Dockerfile` 은 스냅샷을 이미지에 넣지 않습니다. 컨테이너가 켜질 때 `REDLINE_SNAPSHOT_URL` 에서 묶음을 받아 풀고, `demo/runs/` 의 저장된 실행을 원장에 넣은 뒤 화면을 띄웁니다. API 키가 없으면 저장된 실행만 볼 수 있는 재현 모드로 동작합니다.

```bash
python -m redline.snapshot pack                      # dist/redline_snapshot.db.gz 와 SHA-256
docker build -t redline . && docker run -p 7860:7860 -e REDLINE_SNAPSHOT_URL=... -e ANTHROPIC_API_KEY=... -e REDLINE_ACCESS_CODE=... redline
```

Hugging Face Spaces 에는 `deploy/hf_space.py` 가 한 번에 올립니다. 스냅샷은 비공개 데이터셋에 두고, Space 에는 git 이 추적하는 코드와 재현용 기록만 올립니다. 비밀값(API 키, 데이터셋 읽기 토큰, 실행 코드)은 저장소 밖의 파일에서 읽어 Space 비밀값으로 넣거나, Space 설정에서 직접 넣습니다.

```bash
hf auth login
python deploy/hf_space.py --dry-run                  # 올라갈 파일 목록 확인
python deploy/hf_space.py --secret ANTHROPIC_API_KEY=@<키 파일> --secret REDLINE_SNAPSHOT_TOKEN=@<토큰 파일> --secret REDLINE_ACCESS_CODE=@<코드 파일>
python deploy/hf_space.py --skip-snapshot --public   # 공개로 전환
```

`REDLINE_DAILY_USD_CAP` 은 서버의 실행 기록으로 셉니다. 서버가 다시 켜지면 기록이 비워지므로, 데모용 API 키에는 제공자 쪽 사용 한도도 함께 걸어 두는 것이 안전합니다.

## 평가

오류를 일부러 심은 합성 메모 12건(개발용 4, 동결 평가용 8)으로 탐지율·오탐률·인용 일치·시간·비용을 잽니다.
정답 키의 수치와 인용은 코드가 스냅샷과 대조해 확인합니다. 작성 규칙과 채점 규칙은 [eval/README.md](eval/README.md)에 있습니다.

```bash
python -m redline.eval.keys                               # 정답 키 검증
python -m redline.eval.run --split eval --system A0 A1 A2 # A0 단일 프롬프트 · A1 검증만 · A2 전체
python -m redline.eval.score --split eval --detail
```

결과는 `eval/results/` 에 실행 기록과 함께 둡니다.

### 결과 (동결 평가용 8건, 오류 48건 · 정상 주장 97건)

시스템을 커밋 `08d2877` 에서 동결한 뒤 시스템마다 한 번 실행했습니다.

| 시스템 | 탐지율 | 오탐률 | 정상을 '약함'으로 | 인용 일치 | 평균 시간 | 평균 비용 |
|---|---|---|---|---|---|---|
| A0 단일 프롬프트 (도구 · 공시 없음) | 66.7% (32/48) | 1.0% (1/97) | 3.1% | 근거 없음 | 63초 | $0.14 |
| A1 검색 · 도구 + 검증만 | 95.8% (46/48) | 0.0% (0/97) | 6.2% | 100% (128건) | 98초 | $0.85 |
| **A2 REDLINE 전체** | **97.9% (47/48)** | **0.0% (0/97)** | **0.0%** | **100% (292건)** | **209초** | **$1.78** |

- 목표(탐지율 85% 이상, 오탐률 10% 이하, 인용 일치 100%, 메모당 10분 · 3달러 이내)를 모두 충족했습니다. 탐지율의 95% 구간은 89.1~99.6% 입니다.
- A0 와 A1 의 차이는 공시를 조회하는 도구에서 나옵니다 ('낡은 정보' 0/8 → 8/8). A1 과 A2 의 탐지율 차이는 1건이라 이 표본으로는 구분되지 않고, 달라진 것은 정상 주장을 '약함'으로 남긴 건수입니다 (6건 → 0건).
- 놓친 1건은 판정이 아니라 주장 분해에서 빠진 결론 구절이었습니다. 채점 규칙, 규칙 민감도, 오답, 사람이 읽은 표본은 [eval/README.md](eval/README.md#결과-평가용-8건-2026-12-04) 에 적었습니다.

## 저장소 구성

```
app.py                  Streamlit 화면
app.css                 화면 스타일 (색 · 서체는 기획서 · 발표 자료와 같음)
static/                 화면 서체 (Pretendard, JetBrains Mono · SIL OFL 1.1)
src/redline/
  graph.py              LangGraph 상태 그래프 (실행 · 승인 · 재개)
  agents/               planner, research(검증 · 반증 도구 루프), judge, premortem, prompts, schemas
  tools/                도구 7종과 실행기 (기준일 · 단위 · 인용 규칙)
  sec/                  SEC EDGAR 수집 · 파싱
  index/                BM25 + 임베딩 검색 (RRF 결합)
  evidence.py           근거 검사 (인용 대조, 수치 · 계산 ID 확인)
  redlines.py           레드라인 조건과 코드 재계산
  monitor.py            ⑥ Monitor
  llm.py                Claude 호출, 호출 · 시간 · 비용 한도
  eval/                 평가 도구 (키 검증, 기준선, 실행, 채점)
  snapshot.py           스냅샷 묶기 · 받기
  demo.py               재현용 실행 기록 내보내기 · 넣기
eval/                   평가 메모, 정답 키, 결과
demo/                   재현용 실행 기록 (모델 호출 없이 다시 보기)
deploy/hf_space.py      Hugging Face Spaces 배포
Dockerfile              데모 서버 이미지
tests/                  단위 · 그래프 · 화면 테스트
```

## 사용 기술

Python 3.12 · LangGraph · Claude API (Anthropic Python SDK) · SQLite · Streamlit · ONNX Runtime (multilingual-e5-small 임베딩)

| 역할 | 모델 |
|---|---|
| 주장 분해 | Claude Haiku 5.5 |
| 분해 누락 점검 · 검증 계획 · 사실 검증 · 반증 탐색 · 새 공시 읽기 | Claude Sonnet 5.5 |
| 판정 · 사전 부검 | Claude Opus 5.5 |

## 데이터와 한계

- 데이터는 SEC EDGAR 의 공개 공시입니다 (10-K, 10-Q, 8-K 와 XBRL 재무수치). 대상은 미국 상장 비금융 6개사(NVDA, AMAT, TSLA, MSFT, LLY, BA)와 비교용 동종기업 33개사이며, 2023년 1월 이후 접수분을 수집했습니다. 원문은 저장소에 올리지 않고, 화면에는 링크와 짧은 인용만 표시합니다. 자세한 출처와 라이선스는 [NOTICE.md](NOTICE.md)에 있습니다.
- 동종기업은 수치(XBRL)만 수집했습니다. 원문 검색은 대상 6개사에만 됩니다.
- 세그먼트·고객별 수치처럼 차원이 붙은 값은 XBRL 조회가 아니라 본문 검색으로 확인합니다.
- 공시에 없는 사실(경쟁사 계획, 시장 전망, 뉴스)은 확인할 수 없고, 그런 주장은 '검증 불가'나 '약함'이 됩니다.
- 정정 공시(10-K/A, 10-Q/A)는 수집하지 않았습니다.
- 평가 메모는 합성이며 실제 투자 의견이 아닙니다.

## 라이선스

코드는 MIT 라이선스입니다 ([LICENSE](LICENSE)). 데이터, 모델, 라이브러리의 출처와 조건은 [NOTICE.md](NOTICE.md)에 있습니다.

## AI 도구 사용

이 저장소의 코드, 문서, 평가 메모는 Claude Code (Anthropic) 를 써서 작성했습니다. 실행 중의 모델 호출은 모두 Claude API 입니다.
