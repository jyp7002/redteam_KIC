# NOTICE: 데이터 출처, 모델, 라이브러리

## 데이터

| 항목 | 내용 |
|---|---|
| 출처 | 미국 증권거래위원회(SEC) EDGAR. `data.sec.gov` 의 submissions · companyfacts API, `www.sec.gov/Archives` 의 공시 원문 |
| 수집일 | 2026-12-03 (UTC) |
| 범위 | 2023-01-03 ~ 2026-11-23 접수분. 10-K 23건, 10-Q 71건, 8-K 240건 (대상 6개사). XBRL 재무수치는 39개사, 회계기간 종료일 2020년 이후 |
| 대상 기업 | AMAT, BA, LLY, MSFT, NVDA, TSLA |
| 비교 기업 (수치만) | ABBV, ADBE, AMD, AMGN, AMZN, AVGO, BMY, CRM, ENTG, F, GD, GE, GM, GOOGL, IBM, INTC, JNJ, KLAC, LCID, LMT, LRCX, MRK, MRVL, MU, NOC, ONTO, ORCL, PFE, QCOM, RIVN, RTX, TER, TXN |
| 이용 조건 | EDGAR 는 공개 데이터로 인증키 없이 이용할 수 있습니다. SEC 공정 접근 정책(초당 10회 이하, User-Agent 에 연락처 명시)을 따르며, 이 프로젝트는 초당 2회 이하로 요청합니다 |
| 재배포 | 공시 원문과 수집 스냅샷은 저장소에 포함하지 않습니다. 화면과 결과물에는 SEC 원문 링크와 판정에 필요한 짧은 인용만 표시합니다. 스냅샷은 `python -m redline.sec.ingest` 로 다시 만들 수 있습니다 |
| 개인정보 | 개인정보와 비공개 정보는 다루지 않습니다 |

평가 메모(`eval/memos/`)는 위 공시 수치를 바탕으로 쓴 합성 문서이며, 일부러 틀린 내용을 담고 있습니다. 실제 투자 의견이나 분석으로 쓰면 안 됩니다.

## 모델

| 모델 | 용도 | 제공 | 라이선스 · 조건 |
|---|---|---|---|
| Claude Haiku 5.5 · Sonnet 5.5 · Opus 5.5 | 주장 분해, 조사, 판정, 사전 부검, 새 공시 읽기 | Anthropic API | Anthropic 상용 약관 |
| intfloat/multilingual-e5-small (ONNX) | 공시 문단 임베딩 (검색) | Hugging Face Hub | MIT |

## 라이브러리

설치해 쓴 버전과 라이선스입니다 (패키지 메타데이터 기준).

| 패키지 | 버전 | 라이선스 |
|---|---|---|
| anthropic | 2.16.0 | Apache-2.0 |
| langgraph | 1.2.25 | MIT |
| langgraph-checkpoint-sqlite | 3.1.3 | MIT |
| streamlit | 1.68.0 | Apache-2.0 |
| pydantic | 2.14.4 | MIT |
| httpx | 0.29.0 | BSD-3-Clause |
| beautifulsoup4 | 4.15.0 | MIT |
| lxml | 6.2.1 | BSD-3-Clause |
| numpy | 2.5.5 | BSD-3-Clause 외 |
| onnxruntime | 1.32.0 | MIT |
| tokenizers | 0.23.3 | Apache-2.0 |
| huggingface_hub | 2.5.0 | Apache-2.0 |
| pypdf | 7.2.0 | BSD-3-Clause |
| python-docx | 1.2.0 | MIT |
| pytest (개발용) | 9.2.0 | MIT |
| SQLite | Python 내장 | Public Domain |

## 서체

화면에 쓰는 서체 파일을 `static/` 에 함께 둡니다. 둘 다 SIL Open Font License 1.1 이며, 라이선스 전문은 같은 폴더에 있습니다.

| 서체 | 용도 | 저작권 | 라이선스 |
|---|---|---|---|
| Pretendard | 화면 본문과 제목 | Kil Hyung-jin (orioncactus/pretendard) | SIL OFL 1.1 (`static/OFL-Pretendard.txt`) |
| JetBrains Mono | 숫자, 수식, 식별자 | The JetBrains Mono Project Authors | SIL OFL 1.1 (`static/OFL-JetBrainsMono.txt`) |

## AI 도구 사용

코드, 문서, 평가 메모 작성에 Claude Code (Anthropic) 를 사용했습니다.
