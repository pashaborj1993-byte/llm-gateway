FROM python:3.13-slim AS build
WORKDIR /app
COPY pyproject.toml README.md ./
COPY gateway ./gateway
RUN pip install --no-cache-dir --prefix=/install .

FROM python:3.13-slim
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
COPY --from=build /install /usr/local
RUN useradd --create-home --uid 10001 gateway
USER gateway
WORKDIR /home/gateway
EXPOSE 8080
CMD ["uvicorn", "--factory", "gateway.main:app_factory", "--host", "0.0.0.0", "--port", "8080", "--no-access-log"]
