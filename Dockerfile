FROM apify/actor-python:3.13

# OCR engine and language packs. Add more with tesseract-ocr-<lang> (e.g. tesseract-ocr-chi-sim).
USER root
RUN apt-get update \
 && apt-get install -y --no-install-recommends \
      tesseract-ocr tesseract-ocr-eng tesseract-ocr-spa tesseract-ocr-fra \
      tesseract-ocr-deu tesseract-ocr-ita tesseract-ocr-por \
 && rm -rf /var/lib/apt/lists/*
USER myuser

# Install Python dependencies first so code-only changes rebuild fast.
COPY --chown=myuser:myuser requirements.txt ./
RUN echo "Python version:" && python --version \
 && pip install --no-cache-dir -r requirements.txt \
 && echo "Installed packages:" && pip freeze

COPY --chown=myuser:myuser . ./
RUN python3 -m compileall -q src/

CMD ["python3", "-m", "src"]
