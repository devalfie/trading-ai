"""
Trading AI — One-Click Launcher
=================================
Run this script to get started with zero configuration:
    python run.py

This launcher will:
  1. Check Python version (3.11-3.13 required)
  2. Validate/install all dependencies
  3. Run the interactive setup wizard
  4. Launch the demo
  5. Show you what to do next

No configuration needed — works out of the box!
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

# ══════════════════════════════════════════════════════════════
#  Step 0: Python Version Check
# ══════════════════════════════════════════════════════════════

def check_python_version() -> None:
    """Verify Python 3.11-3.13 (3.14 has numba compatibility issues)."""
    major, minor = sys.version_info[:2]
    version_str = f"{major}.{minor}"
    
    if (major, minor) < (3, 11):
        print(f"\n[ERROR] Python 3.11+ required. You have {version_str}")
        print("   Download from: https://www.python.org/downloads/")
        sys.exit(1)
    
    if (major, minor) >= (3, 14):
        print(f"\n[WARNING] Python {version_str} DETECTED - INCOMPATIBILITY WARNING")
        print("")
        print("   The required dependency 'numba' (used by pandas-ta) does not support Python 3.14+")
        print("   ")
        print("   SOLUTIONS:")
        print("   1. Switch to Python 3.13 (RECOMMENDED)")
        print("      Download from: https://www.python.org/downloads/release/python-3131/")
        print("      ")
        print("   2. Continue anyway (may have issues)")
        print("      Many features will fail when pandas-ta tries to import numba")
        print("")
        
        if sys.version_info.major == 3 and sys.version_info.minor >= 14:
            import time
            response = input("Continue with Python 3.14+? (y/N): ").strip().lower()
            if response != 'y':
                print("Please install Python 3.11-3.13 and try again.")
                sys.exit(1)
            print("\nWARNING: Proceeding with Python 3.14+")
            print("Expected issues: Technical analysis indicators may fail\n")
            time.sleep(2)


# ══════════════════════════════════════════════════════════════
#  Step 1: Add src to path
# ══════════════════════════════════════════════════════════════

def setup_path() -> Path:
    """Add src/ to Python path so imports work."""
    root = Path(__file__).parent
    src = root / "src"
    if src.exists() and str(src) not in sys.path:
        sys.path.insert(0, str(src))
    return root


# ══════════════════════════════════════════════════════════════
#  Step 2: Install package
# ══════════════════════════════════════════════════════════════

def install_package(root: Path) -> bool:
    """Install trading-ai in editable mode."""
    print("[SETUP] Installing trading-ai package...")
    
    cmd = [sys.executable, "-m", "pip", "install", "-e", ".", "--break-system-packages", "-q"]
    result = subprocess.run(cmd, cwd=root, capture_output=True, text=True)
    
    if result.returncode != 0:
        print(f"\n[ERROR] Installation failed!")
        print("   Error:", result.stderr[:500])
        print("\n   Try manually:")
        print(f"   cd {root}")
        print(f"   {sys.executable} -m pip install -e . --break-system-packages")
        return False
    
    print("[OK] Package installed successfully!\n")
    return True


# ══════════════════════════════════════════════════════════════
#  Step 3: Check critical dependencies
# ══════════════════════════════════════════════════════════════

def check_critical_deps() -> list[str]:
    """Check if critical packages are available."""
    critical = [
        "pandas", "numpy", "yfinance", "xgboost",
        "sklearn", "scipy", "plotly", "dash", "loguru", "rich", "click",
    ]
    
    missing = []
    for mod in critical:
        try:
            __import__(mod)
        except ImportError:
            missing.append(mod)
    
    return missing


# ══════════════════════════════════════════════════════════════
#  Step 4: Run interactive demo/setup
# ══════════════════════════════════════════════════════════════

def run_interactive_intro() -> None:
    """Show intro and let user choose what to do."""
    try:
        from rich.console import Console
        from rich.panel import Panel
        from rich.prompt import Confirm
        
        console = Console(highlight=False)
        
        console.print("\n")
        console.print(Panel(
            "[bold cyan]Welcome to Trading AI![/bold cyan]\n\n"
            "Professional Autonomous Trading Platform\n"
            "Research-driven • Risk-first • Production-grade",
            border_style="cyan",
            padding=(1, 2),
        ))
        
        console.print("\nWhat would you like to do?\n")
        
        if Confirm.ask("  1. Run the interactive setup wizard (recommended for first time)?", default=True):
            from trading_ai.cli.setup_wizard import run_setup_wizard
            run_setup_wizard(env_path=Path(".env"))
            console.print("\n[OK] Setup complete!\n")
        
        if Confirm.ask("  2. Run the live demo (20 seconds, downloads real AAPL data)?", default=True):
            from trading_ai.cli.demo import run_demo
            run_demo(symbol="AAPL", since="2021-01-01")
        
        # Show next steps
        console.print(Panel(
            "\n".join([
                "[bold]📚 Next Steps:[/bold]",
                "",
                "  [cyan]trading-ai analyse AAPL[/cyan] — Instant signal analysis",
                "  [cyan]trading-ai backtest --symbol AAPL --start 2022-01-01[/cyan] — Historical backtest",
                "  [cyan]trading-ai run --symbols AAPL,MSFT --paper[/cyan] — Paper trading",
                "  [cyan]trading-ai dashboard --port 8050[/cyan] — Live dashboard",
                "  [cyan]trading-ai --help[/cyan] — Full command reference",
                "",
                "[muted]📖 Read README.md for detailed documentation[/muted]",
            ]),
            title="[bold cyan]You're Ready![/bold cyan]",
            border_style="cyan",
            padding=(0, 2),
        ))
        console.print()
        
    except ImportError:
        # Fallback for systems without rich
        print("\n" + "=" * 60)
        print("  Trading AI — Welcome!")
        print("=" * 60)
        print("\nWhat would you like to do?")
        print("  1. Run setup wizard (recommended)")
        print("  2. Run demo")
        print("  3. Exit")
        
        choice = input("\nEnter choice (1-3): ").strip()
        
        if choice == "1":
            from trading_ai.cli.setup_wizard import run_setup_wizard
            run_setup_wizard(env_path=Path(".env"))
        elif choice == "2":
            from trading_ai.cli.demo import run_demo
            run_demo()
        
        print("\nNext: trading-ai --help")


# ══════════════════════════════════════════════════════════════
#  Main launcher
# ══════════════════════════════════════════════════════════════

def main() -> None:
    """Main entry point."""
    print("\n")
    print("[AI] Trading AI — One-Click Launcher")
    print("=" * 60)
    
    # Step 0: Check Python
    check_python_version()
    
    # Step 1: Setup paths
    root = setup_path()
    
    # Step 2: Install package
    if not install_package(root):
        sys.exit(1)
    
    # Step 3: Check critical deps
    missing = check_critical_deps()
    if missing:
        print(f"[WARNING] Missing packages: {', '.join(missing)}")
        print("   Some features may not work.")
        print("   Try: pip install -e .[all]\n")
    
    # Step 4: Interactive intro
    try:
        run_interactive_intro()
    except Exception as exc:
        print(f"\n[ERROR] Error during demo: {exc}")
        print("\nTroubleshooting:")
        print("  • Check internet connection for data download")
        print("  • Try: trading-ai demo --symbol AAPL --since 2021-01-01")
        print("  • Read README.md for more help")
        sys.exit(1)


if __name__ == "__main__":
    main()
