# Base Apify Python 3.12 Actor image
FROM apify/actor-python:3.12

# Copy requirements first to leverage Docker layer caching
COPY requirements.txt ./

# Install Python dependencies and verify runtime versions
RUN echo "Python version:" \
    && python3 --version \
    && echo "Pip version:" \
    && pip --version \
    && echo "Installing dependencies:" \
    && pip install --no-cache-dir -r requirements.txt \
    && echo "All installed Python packages:" \
    && pip freeze

# Copy the rest of the Actor source code into the container
COPY . ./

# Compile Python bytecode to catch syntax errors at build time
RUN python3 -m compileall -q src/

# Run the Actor entrypoint
CMD ["python3", "-m", "src.main"]
