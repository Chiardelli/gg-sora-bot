"""Modelo de dados estruturado para novidades coletadas pelas fontes.

Todas as fontes (YouTube, iTunes, Google News, Melon, Radar de Girl Groups)
produzem instâncias de `UpdateItem` em vez de strings já formatadas. Isso
permite:
- separar plantões urgentes (MV/álbum novo) da Edição Diária (almoço/noite);
- deduplicar eventos entre fontes diferentes e entre execuções;
- filtrar boy groups e grupos silenciados (/mute) de forma centralizada;
- renderizar HTML limpo com hyperlinks e imagens/capas no Telegram;
- gerar o resumo semanal com base nos acontecimentos reais, não só contadores.
"""
from dataclasses import dataclass, field
import hashlib
import re
import time


def normalize_group_name(name):
    """Normaliza nome de grupo pra comparação case-insensitive e sem ruído."""
    if not name:
        return ""
    cleaned = re.sub(r"[\s\-_.'’\"`]+", "", name.strip().lower())
    return cleaned


def stable_item_id(prefix, *parts):
    raw = "|".join(str(p or "") for p in parts)
    digest = hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]
    return f"{prefix}:{digest}"


@dataclass
class UpdateItem:
    id: str
    group: str
    source: str  # youtube | itunes | google_news | melon | kpop_rss | reddit
    kind: str  # mv | release | comeback | debut | teaser | news | video | short | chart
    title: str
    url: str = ""
    summary: str = ""
    image_url: str = ""
    source_name: str = ""
    language: str = "pt-BR"
    published_ts: float = field(default_factory=time.time)
    is_favorite: bool = False
    urgent: bool = False
    extra_sources_count: int = 0
    extra_links: dict = field(default_factory=dict)
    duration_seconds: int = 0

    def to_dict(self):
        return {
            "id": self.id,
            "group": self.group,
            "source": self.source,
            "kind": self.kind,
            "title": self.title,
            "url": self.url,
            "summary": self.summary,
            "image_url": self.image_url,
            "source_name": self.source_name,
            "language": self.language,
            "published_ts": self.published_ts,
            "is_favorite": self.is_favorite,
            "urgent": self.urgent,
            "extra_sources_count": self.extra_sources_count,
            "extra_links": dict(self.extra_links or {}),
            "duration_seconds": self.duration_seconds,
        }

    @classmethod
    def from_dict(cls, data):
        return cls(
            id=data.get("id") or stable_item_id("item", data.get("title"), data.get("url")),
            group=data.get("group") or "",
            source=data.get("source") or "unknown",
            kind=data.get("kind") or "news",
            title=data.get("title") or "",
            url=data.get("url") or "",
            summary=data.get("summary") or "",
            image_url=data.get("image_url") or "",
            source_name=data.get("source_name") or "",
            language=data.get("language") or "pt-BR",
            published_ts=float(data.get("published_ts") or 0.0),
            is_favorite=bool(data.get("is_favorite", False)),
            urgent=bool(data.get("urgent", False)),
            extra_sources_count=int(data.get("extra_sources_count") or 0),
            extra_links=dict(data.get("extra_links") or {}),
            duration_seconds=int(data.get("duration_seconds") or 0),
        )

    def brief_text(self):
        """Representação curta pra histórico (/ask, dedup cross-run, resumo semanal)."""
        body = self.summary or self.title
        prefix = f"{self.group} — " if self.group else ""
        return f"{prefix}{body}"
