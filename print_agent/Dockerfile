ARG BUILD_FROM
FROM $BUILD_FROM

# CUPS does the printing: its driverless "everywhere" model talks to any AirPrint / IPP Everywhere printer and
# converts the PDF to whatever the printer accepts (cups-filters + ghostscript).
RUN apk add --no-cache python3 py3-pip py3-requests tzdata cups cups-client cups-filters ghostscript \
 && pip3 install --no-cache-dir --break-system-packages "zeroconf>=0.132"

COPY agent.py /app/agent.py
CMD ["python3", "-u", "/app/agent.py"]
