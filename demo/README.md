# 재현용 실행 기록

`runs/*.json` 은 실제로 실행해 저장한 결과입니다 (판정, 근거, 진행 기록, 승인, 감시 결과).
데모 서버가 처음 켜질 때 원장에 넣어, 모델을 다시 호출하지 않고도 화면에서 볼 수 있게 합니다.

```bash
python -m redline.demo export <run_id>    # 내 원장의 실행을 runs/ 로 내보내기
python -m redline.demo seed               # runs/ 의 실행을 원장에 넣기
```
