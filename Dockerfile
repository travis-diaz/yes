FROM mcr.microsoft.com/playwright/python:v1.57.0-noble

WORKDIR /app
RUN which git || (apt-get update && apt-get install -y --no-install-recommends git && rm -rf /var/lib/apt/lists/*)

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY . .
CMD ["python", "-u", "main.py"]
