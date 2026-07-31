FROM python:3.13-slim

WORKDIR /app

COPY llm_gateway/requirements.txt /app/requirements.txt
RUN pip install --no-cache-dir -r /app/requirements.txt

COPY llm_gateway /app/llm_gateway

EXPOSE 8100

CMD ["uvicorn", "llm_gateway.main:app", "--host", "0.0.0.0", "--port", "8100"]
