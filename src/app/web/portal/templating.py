from pathlib import Path

from app.web.shared.templating import make_templates

templates = make_templates(Path(__file__).parent / "templates")
