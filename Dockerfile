FROM python:3.13-slim
WORKDIR /app
COPY ecom ecom
COPY run.py .
RUN useradd --create-home app && mkdir /shop && chown app /shop
USER app
# One folder per shop: brand.json, config.json, images/, and the database it creates.
ENV ECOM_HOME=/shop
VOLUME /shop
ENTRYPOINT ["python", "run.py"]
CMD ["check"]
