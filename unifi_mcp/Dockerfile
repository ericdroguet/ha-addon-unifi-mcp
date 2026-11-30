FROM python:3.12-slim
RUN pip install --no-cache-dir 'mcp==1.26.0' 'httpx==0.28.1'
COPY main.py /main.py
CMD ["python","-u","/main.py"]
