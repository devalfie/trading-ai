#!/bin/bash
# Trading AI — Linux/Mac Quick Start
# Run this to launch the trading AI platform with one click!
#
# Usage:
#   chmod +x start.sh
#   ./start.sh

set -e

echo ""
echo "============================================================"
echo "  Trading AI - Launcher"
echo "============================================================"
echo ""

# Check Python version
if ! command -v python3 &> /dev/null; then
    echo "ERROR: Python 3 is not installed"
    echo "Install Python 3.11+ from https://www.python.org/downloads/"
    exit 1
fi

PYTHON_VERSION=$(python3 --version 2>&1 | awk '{print $2}')
echo "Detected Python: $PYTHON_VERSION"
echo ""

# Check Python version is 3.11+
PYTHON_MAJOR=$(echo $PYTHON_VERSION | cut -d. -f1)
PYTHON_MINOR=$(echo $PYTHON_VERSION | cut -d. -f2)

if [ "$PYTHON_MAJOR" -lt 3 ] || ([ "$PYTHON_MAJOR" -eq 3 ] && [ "$PYTHON_MINOR" -lt 11 ]); then
    echo "ERROR: Python 3.11+ required (you have $PYTHON_VERSION)"
    exit 1
fi

if [ "$PYTHON_MINOR" -ge 14 ]; then
    echo "⚠️  Python $PYTHON_VERSION detected"
    echo "   Recommended: Python 3.11, 3.12, or 3.13"
    echo "   Some dependencies may have compatibility issues"
    echo ""
fi

# Run the launcher
echo "Launching Trading AI..."
python3 run.py
