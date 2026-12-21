FROM apify/actor-python:3.13

# OCR engine and language packs. Add more with tesseract-ocr-<lang> (e.g. tesseract-ocr-chi-sim).
USER root
RUN apt-get update \
 && apt-get install -y --no-install-recommends \
      tesseract-ocr tesseract-ocr-eng tesseract-ocr-spa tesseract-ocr-fra \
      tesseract-ocr-deu tesseract-ocr-ita tesseract-ocr-por \
 && rm -rf /var/lib/apt/lists/*
USER myuser

# One OpenMP thread per Tesseract call: the Actor already runs pages in parallel, and Tesseract's
# OpenMP threads slow to minutes per page when they compete with other workers for the same cores.
ENV OMP_THREAD_LIMIT=1

# Install Python dependencies first so code-only changes rebuild fast.
COPY --chown=myuser:myuser requirements.txt requirements-accurate.txt ./
RUN echo "Python version:" && python --version \
 && pip install --no-cache-dir -r requirements.txt \
 && pip install --no-cache-dir --extra-index-url https://download.pytorch.org/whl/cpu -r requirements-accurate.txt \
 && echo "Installed packages:" && pip freeze

# Bake Docling's layout and table models into the image so accurate-mode runs never download them.
ENV DOCLING_ARTIFACTS_PATH=/home/myuser/docling-models
RUN python -c "from pathlib import Path; from docling.utils.model_downloader import download_models; \
download_models(Path('$DOCLING_ARTIFACTS_PATH'), with_layout=True, with_tableformer=True, \
with_form_field_classifier=False, with_code_formula=False, with_picture_classifier=False, with_rapidocr=False)"
ENV HF_HUB_OFFLINE=1

COPY --chown=myuser:myuser . ./
RUN python3 -m compileall -q src/

CMD ["python3", "-m", "src"]
