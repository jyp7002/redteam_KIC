# REDLINE 데모 서버. 스냅샷은 이미지에 넣지 않고, 켜질 때 REDLINE_SNAPSHOT_URL 에서 받아 옵니다.
#   docker build -t redline .
#   docker run -p 7860:7860 -e ANTHROPIC_API_KEY=... -e REDLINE_SNAPSHOT_URL=... -e REDLINE_ACCESS_CODE=... redline
FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 PYTHONIOENCODING=utf-8 PIP_NO_CACHE_DIR=1 \
    REDLINE_DATA_DIR=/app/data REDLINE_MODEL_DIR=/app/models HOME=/app

WORKDIR /app
# 평가를 돌린 환경과 같은 버전으로 설치합니다
COPY pyproject.toml README.md constraints.txt ./
COPY src ./src
RUN pip install -e . -c constraints.txt

# 임베딩 모델을 이미지에 넣어 첫 검색이 느리지 않게 합니다
RUN python -m redline.snapshot model

COPY app.py app.css NOTICE.md LICENSE ./
COPY static ./static
COPY .streamlit ./.streamlit
COPY eval/memos/dev ./eval/memos/dev
COPY demo ./demo

# 원장·체크포인트·캐시를 쓸 수 있게 (Hugging Face Spaces 등은 root 가 아닌 사용자로 실행)
RUN mkdir -p /app/data /app/.cache && chmod -R 777 /app/data /app/models /app/.cache /app/.streamlit

EXPOSE 7860
# 호스팅 화면은 다른 주소의 틀(iframe) 안에서 열리므로, 파일 올리기가 막히지 않게 CORS · XSRF 검사를 끕니다. 새 실행은 접근 코드로 보호합니다.
CMD ["sh", "-c", "python -m redline.snapshot fetch; python -m redline.demo seed; exec streamlit run app.py --server.port ${PORT:-7860} --server.address 0.0.0.0 --server.enableCORS false --server.enableXsrfProtection false"]
