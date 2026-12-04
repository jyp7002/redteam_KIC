# REDLINE 데모 서버. 스냅샷은 이미지에 넣지 않고, 켜질 때 REDLINE_SNAPSHOT_URL 에서 받아 옵니다.
#   docker build -t redline .
#   docker run -p 7860:7860 -e ANTHROPIC_API_KEY=... -e REDLINE_SNAPSHOT_URL=... -e REDLINE_ACCESS_CODE=... redline
FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 PYTHONIOENCODING=utf-8 PIP_NO_CACHE_DIR=1 \
    REDLINE_DATA_DIR=/app/data REDLINE_MODEL_DIR=/app/models HOME=/app

WORKDIR /app
COPY pyproject.toml README.md ./
COPY src ./src
RUN pip install -e .

# 임베딩 모델을 이미지에 넣어 첫 검색이 느리지 않게 합니다
RUN python -m redline.snapshot model

COPY app.py NOTICE.md ./
COPY .streamlit ./.streamlit
COPY eval/memos/dev ./eval/memos/dev
COPY demo ./demo

# 원장·체크포인트를 쓸 수 있게 (일부 호스팅은 임의 사용자로 실행)
RUN mkdir -p /app/data && chmod -R 777 /app/data /app/models

EXPOSE 7860
CMD ["sh", "-c", "python -m redline.snapshot fetch; python -m redline.demo seed; exec streamlit run app.py --server.port ${PORT:-7860} --server.address 0.0.0.0"]
