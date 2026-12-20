#!/usr/bin/env python3
"""
ServerCloner — экспорт сервера в бандл и перенос сообщений (каналы, форумы, треды).

  python main.py export --source <guild_id>
  python main.py import --bundle bundles/<id> --target <guild_id> --map ../MassChannelCreater/state.json
"""

from __future__ import annotations
import argparse, asyncio, json, os, re, sys
from datetime import datetime
from pathlib import Path
import discord
from dotenv import load_dotenv

HERE = Path(__file__).resolve().parent
HOOK_NAME = "DiscordToolKit"
SEND_PAUSE, PAGE_PAUSE = 0.6, 0.4
HOOKS: dict[int, discord.Webhook] = {}

CTYPE = {
    discord.ChannelType.text: "text",
    discord.ChannelType.news: "news",
    discord.ChannelType.voice: "voice",
    discord.ChannelType.category: "category",
    discord.ChannelType.forum: "forum",
    discord.ChannelType.stage_voice: "stage",
}


def die(m):
    sys.exit(f"[!] {m}")


def token() -> str:
    load_dotenv(HERE / ".env")
    load_dotenv(HERE.parent / ".env")
    return os.getenv("DISCORD_TOKEN") or die("нет DISCORD_TOKEN в .env")


async def ask(prompt: str, default: str = "") -> str:
    suffix = f" [{default}]" if default else ""
    return (await asyncio.to_thread(input, f"{prompt}{suffix}: ")).strip() or default


async def confirm(prompt: str) -> bool:
    return (await ask(f"{prompt} (y/n)", "n")).lower().startswith(("y", "д"))


def parse_selection(text: str, n: int) -> set[int]:
    t = text.strip().lower().replace(" ", "")
    if t in ("all", "*"):
        return set(range(1, n + 1))
    if t in ("none", "-"):
        return set()
    neg = t.startswith("!")
    if neg:
        t = t[1:]
    picked: set[int] = set()
    for part in t.split(","):
        if not part:
            continue
        try:
            if "-" in part:
                a, b = part.split("-", 1)
                picked.update(range(int(a), int(b) + 1))
            else:
                picked.add(int(part))
        except ValueError:
            die(f"не понял выбор: {part}")
    picked = {i for i in picked if 1 <= i <= n}
    return set(range(1, n + 1)) - picked if neg else picked


def safe_name(s: str) -> str:
    return re.sub(r"[^\w.\-]+", "_", s)[:80] or "file"


def fmt_date(iso: str) -> str:
    try:
        return datetime.fromisoformat(iso).strftime("%d.%m.%Y %H:%M")
    except Exception:
        return iso


def split_text(text: str, limit: int) -> list[str]:
    if not text:
        return []
    out = []
    while len(text) > limit:
        cut = text.rfind("\n", 0, limit)
        if cut < limit // 2:
            cut = limit
        out.append(text[:cut])
        text = text[cut:].lstrip("\n")
    if text:
        out.append(text)
    return out


# ---------------------------------------------------------------- сериализация
def dump_overwrites(ch) -> list[dict]:
    out = []
    for target, ow in ch.overwrites.items():
        a, d = ow.pair()
        out.append(
            {
                "kind": "role" if isinstance(target, discord.Role) else "member",
                "id": target.id,
                "allow": a.value,
                "deny": d.value,
            }
        )
    return out


def dump_channel(ch) -> dict:
    d = {
        "id": ch.id,
        "name": ch.name,
        "type": CTYPE.get(ch.type, "text"),
        "position": ch.position,
        "parent_id": getattr(ch, "category_id", None),
        "overwrites": dump_overwrites(ch),
    }
    for attr, key in (
        ("topic", "topic"),
        ("slowmode_delay", "slowmode"),
        ("nsfw", "nsfw"),
    ):
        if hasattr(ch, attr):
            d[key] = getattr(ch, attr)
    if ch.type is discord.ChannelType.voice:
        d["bitrate"], d["user_limit"] = ch.bitrate, ch.user_limit
    if ch.type is discord.ChannelType.forum:
        d["tags"] = [
            {
                "id": t.id,
                "name": t.name,
                "emoji": str(t.emoji) if t.emoji else None,
                "moderated": t.moderated,
            }
            for t in ch.available_tags
        ]
        d["default_auto_archive_duration"] = ch.default_auto_archive_duration
    return d


def dump_thread(t) -> dict:
    return {
        "id": t.id,
        "parent_id": t.parent_id,
        "name": t.name,
        "private": t.type is discord.ChannelType.private_thread,
        "archived": t.archived,
        "locked": t.locked,
        "auto_archive_duration": t.auto_archive_duration,
        "applied_tags": [tag.id for tag in getattr(t, "applied_tags", [])],
        "owner_id": t.owner_id,
    }


async def dump_message(m, bundle: Path, with_files: bool, max_size: int) -> dict:
    atts = []
    for a in m.attachments:
        rec = {
            "id": a.id,
            "filename": a.filename,
            "size": a.size,
            "url": a.url,
            "local": None,
        }
        if with_files and a.size <= max_size:
            p = bundle / "files" / f"{a.id}_{safe_name(a.filename)}"
            if not p.exists():
                try:
                    await a.save(p)
                except (discord.HTTPException, OSError):
                    p = None
            if p and p.exists():
                rec["local"] = str(p.relative_to(bundle))
        atts.append(rec)
    ref = None
    if m.reference:
        ref = {
            "message_id": m.reference.message_id,
            "channel_id": m.reference.channel_id,
        }
    return {
        "id": m.id,
        "channel_id": m.channel.id,
        "author": {
            "id": m.author.id,
            "name": m.author.name,
            "display": m.author.display_name,
            "avatar": str(m.author.display_avatar.url),
            "bot": m.author.bot,
        },
        "created_at": m.created_at.isoformat(),
        "edited_at": m.edited_at.isoformat() if m.edited_at else None,
        "content": m.content,
        "embeds": [e.to_dict() for e in m.embeds],
        "attachments": atts,
        "stickers": [{"id": s.id, "name": s.name, "url": s.url} for s in m.stickers],
        "reactions": [{"emoji": str(r.emoji), "count": r.count} for r in m.reactions],
        "pinned": m.pinned,
        "reference": ref,
    }


# ---------------------------------------------------------------- экспорт
async def collect_threads(guild) -> list[discord.Thread]:
    found = {t.id: t for t in guild.threads}
    try:
        for t in await guild.active_threads():
            found[t.id] = t
    except discord.HTTPException:
        pass
    for ch in guild.channels:
        if isinstance(ch, (discord.TextChannel, discord.ForumChannel)):
            try:
                async for t in ch.archived_threads(limit=None):
                    found[t.id] = t
            except discord.HTTPException:
                pass
    return list(found.values())


async def do_export(guild, out: Path, max_size: int):
    bundle = out
    (bundle / "messages").mkdir(parents=True, exist_ok=True)
    (bundle / "files").mkdir(parents=True, exist_ok=True)

    threads = await collect_threads(guild)
    structure = {
        "version": 1,
        "guild": {
            "id": guild.id,
            "name": guild.name,
            "features": list(guild.features),
            "verification_level": str(guild.verification_level),
            "explicit_content_filter": str(guild.explicit_content_filter),
            "rules_channel_id": guild.rules_channel.id if guild.rules_channel else None,
            "public_updates_channel_id": guild.public_updates_channel.id
            if guild.public_updates_channel
            else None,
            "system_channel_id": guild.system_channel.id
            if guild.system_channel
            else None,
        },
        "roles": [
            {
                "id": r.id,
                "name": r.name,
                "color": str(r.colour),
                "hoist": r.hoist,
                "mentionable": r.mentionable,
                "permissions": r.permissions.value,
                "managed": r.managed,
                "position": r.position,
            }
            for r in guild.roles
        ],
        "channels": [dump_channel(c) for c in guild.channels],
        "threads": [dump_thread(t) for t in threads],
    }
    (bundle / "structure.json").write_text(
        json.dumps(structure, ensure_ascii=False, indent=2), "utf-8"
    )
    print(
        f"\nструктура сохранена: {len(structure['channels'])} каналов, {len(threads)} тредов"
    )

    targets = [
        c
        for c in guild.channels
        if isinstance(
            c, (discord.TextChannel, discord.VoiceChannel, discord.ForumChannel)
        )
    ]
    targets += threads
    targets = [c for c in targets if not isinstance(c, discord.CategoryChannel)]
    by_id = {c.id: c for c in targets}

    print("\nЧто копируем по сообщениям:\n")
    rows = []
    for c in targets:
        if isinstance(c, discord.Thread):
            label = f"↳ {c.name}"
            kind = (
                "forum-post" if isinstance(c.parent, discord.ForumChannel) else "thread"
            )
            count = getattr(c, "message_count", None) or "?"
        else:
            label, kind, count = c.name, CTYPE.get(c.type, "text"), "?"
        rows.append((c.id, label, kind, count))
        print(f"[{len(rows):>3}] {label[:48]:<50} {kind:<11} {count}")

    sel = await ask("\nномера / диапазоны / all / none / !1,3 (всё кроме)")
    chosen = parse_selection(sel, len(rows))
    with_files = await confirm("Скачивать вложения на диск?")

    manifest = {
        "source_guild": guild.id,
        "source_name": guild.name,
        "exported_at": datetime.utcnow().isoformat(),
        "channels": {},
    }
    total = 0
    for idx in sorted(chosen):
        cid, label, kind, _ = rows[idx - 1]
        ch = by_id[cid]
        path = bundle / "messages" / f"{cid}.jsonl"
        n = skipped = 0
        print(f"\n→ {label}")
        with path.open("w", encoding="utf-8") as f:
            try:
                async for m in ch.history(limit=None, oldest_first=True):
                    if m.type not in (
                        discord.MessageType.default,
                        discord.MessageType.reply,
                    ):
                        skipped += 1
                        continue
                    rec = await dump_message(m, bundle, with_files, max_size)
                    f.write(json.dumps(rec, ensure_ascii=False) + "\n")
                    n += 1
                    if n % 100 == 0:
                        print(f"   {n}...")
                        await asyncio.sleep(PAGE_PAUSE)
            except discord.Forbidden:
                print("   ! нет доступа к истории")
        manifest["channels"][str(cid)] = {
            "name": label,
            "kind": kind,
            "messages": n,
            "skipped": skipped,
            "parent_id": getattr(ch, "parent_id", None),
        }
        total += n
        print(f"   готово: {n} (пропущено системных: {skipped})")
        (bundle / "manifest.json").write_text(
            json.dumps(manifest, ensure_ascii=False, indent=2), "utf-8"
        )

    print(f"\nЭкспорт завершён. Сообщений: {total}. Бандл: {bundle}")


# ---------------------------------------------------------------- импорт
def load_map(path: Path) -> dict[int, int]:
    st = json.loads(path.read_text("utf-8"))
    out = {}
    for group in ("roles", "channels"):
        for key, new_id in st.get(group, {}).items():
            old = key.rsplit("_", 1)[-1]
            if old.isdigit():
                out[int(old)] = int(new_id)
    return out


async def ensure_threads(guild, bundle, idmap, state):
    structure = json.loads((bundle / "structure.json").read_text("utf-8"))
    for t in structure["threads"]:
        if str(t["id"]) in state["threads"]:
            continue
        parent = guild.get_channel(idmap.get(t["parent_id"]))
        if parent is None:
            continue
        try:
            if isinstance(parent, discord.ForumChannel):
                names = {tag.name for tag in parent.available_tags}
                old_tags = next(
                    (
                        c.get("tags", [])
                        for c in structure["channels"]
                        if c["id"] == t["parent_id"]
                    ),
                    [],
                )
                wanted = {
                    ot["name"] for ot in old_tags if ot["id"] in t["applied_tags"]
                }
                tags = [
                    tag
                    for tag in parent.available_tags
                    if tag.name in wanted and tag.name in names
                ]
                th = await parent.create_thread(
                    name=t["name"],
                    content="-# 📦 архивный пост",
                    applied_tags=tags,
                    reason="clone",
                )
            else:
                th = await parent.create_thread(
                    name=t["name"],
                    auto_archive_duration=t["auto_archive_duration"],
                    reason="clone",
                )
            state["threads"][str(t["id"])] = th.id
            idmap[t["id"]] = th.id
            print(f"  + тред {t['name']}")
            await asyncio.sleep(SEND_PAUSE)
        except discord.HTTPException as e:
            print(f"  ! тред {t['name']}: {e}")
    return idmap


async def get_hook(channel):
    base = channel.parent if isinstance(channel, discord.Thread) else channel
    if base is None or not hasattr(base, "create_webhook"):
        return None
    if base.id in HOOKS:
        return HOOKS[base.id]
    hooks = await base.webhooks()
    hook = next((w for w in hooks if w.name == HOOK_NAME and w.token), None)
    if hook is None:
        hook = await base.create_webhook(name=HOOK_NAME, reason="clone")
    HOOKS[base.id] = hook
    return hook


def clean_username(name: str) -> str:
    name = re.sub(r"(?i)discord|clyde", "•", name).strip()
    return (name or "участник")[:80]


async def send_one(rec, target, hook, bundle, opts, msgmap):
    content = rec.get("content") or ""
    bits = []
    ref = rec.get("reference") or {}
    if ref.get("message_id") and str(ref["message_id"]) in msgmap:
        bits.append(f"[↪ ответ]({msgmap[str(ref['message_id'])]})")
    if opts.timestamps:
        bits.append(fmt_date(rec["created_at"]))
    footer = ("-# " + " · ".join(bits)) if bits else ""

    files = []
    for a in rec.get("attachments", []):
        if a.get("local"):
            p = bundle / a["local"]
            if p.exists() and p.stat().st_size <= opts.max_size:
                files.append(discord.File(p, filename=a["filename"]))
    files = files[:10]

    embeds = []
    if opts.mode == "embed":
        e = discord.Embed(
            description=content[:4096] or None,
            timestamp=datetime.fromisoformat(rec["created_at"]),
        )
        e.set_author(
            name=rec["author"]["display"][:256], icon_url=rec["author"]["avatar"]
        )
        if footer:
            e.set_footer(text=footer.replace("-# ", ""))
        embeds.append(e)
        content = ""
        footer = ""
    else:
        for d in rec.get("embeds", [])[:10]:
            try:
                embeds.append(discord.Embed.from_dict(d))
            except Exception:
                pass
        if opts.mode == "plain":
            head = f"**{rec['author']['display']}** · {fmt_date(rec['created_at'])}"
            content = f"{head}\n{content}" if content else head
            footer = ""

    room = 2000 - (len(footer) + 1 if footer else 0)
    chunks = split_text(content, max(room, 200)) or [""]
    first_id = None
    for i, chunk in enumerate(chunks):
        last = i == len(chunks) - 1
        text = chunk + ("\n" + footer if footer and last else "")
        kw = {
            "content": text.strip() or None,
            "embeds": embeds if i == 0 else [],
            "files": files if i == 0 else [],
        }
        if not any([kw["content"], kw["embeds"], kw["files"]]):
            continue
        if hook:
            kw["username"] = clean_username(rec["author"]["display"])
            if rec["author"].get("avatar"):
                kw["avatar_url"] = rec["author"]["avatar"]
            if isinstance(target, discord.Thread):
                kw["thread_id"] = target.id
            sent = await hook.send(**kw, wait=True)
        else:
            sent = await target.send(**kw)
        if first_id is None:
            first_id = sent.id
            msgmap[str(rec["id"])] = sent.jump_url
        await asyncio.sleep(SEND_PAUSE)
    return first_id


async def do_import(guild, bundle: Path, map_path: Path, opts):
    manifest = json.loads((bundle / "manifest.json").read_text("utf-8"))
    idmap = load_map(map_path)
    state_path = bundle / "import_state.json"
    state = (
        json.loads(state_path.read_text("utf-8"))
        if state_path.exists()
        else {"threads": {}, "progress": {}, "msgmap": {}, "pins": {}}
    )
    idmap.update({int(k): v for k, v in state["threads"].items()})

    print("\nВосстанавливаю треды и посты форумов...")
    idmap = await ensure_threads(guild, bundle, idmap, state)
    state_path.write_text(json.dumps(state, ensure_ascii=False), "utf-8")

    rows = []
    print("\nЧто переносим:\n")
    for cid, info in manifest["channels"].items():
        target = guild.get_channel(idmap.get(int(cid)))
        mark = "ok" if target else "НЕТ ЦЕЛИ"
        rows.append((cid, info, target))
        print(
            f"[{len(rows):>3}] {info['name'][:48]:<50} {info['messages']:>7} сообщ.  {mark}"
        )

    sel = await ask("\nномера / диапазоны / all / none / !1,3")
    chosen = parse_selection(sel, len(rows))
    opts.mode = await ask("Режим: webhook (имя+аватар) / embed / plain", "webhook")
    opts.timestamps = await confirm("Добавлять оригинальную дату?")
    do_pins = await confirm("Закреплять сообщения, которые были закреплены?")

    total = sum(rows[i - 1][1]["messages"] for i in chosen)
    print(
        f"\nК переносу ~{total} сообщений, ориентировочно {total * SEND_PAUSE / 60:.0f} мин."
    )
    if not await confirm("Поехали?"):
        return

    for idx in sorted(chosen):
        cid, info, target = rows[idx - 1]
        if target is None:
            print(f"! {info['name']}: нет целевого канала, пропуск")
            continue
        path = bundle / "messages" / f"{cid}.jsonl"
        if not path.exists():
            continue
        hook = await get_hook(target) if opts.mode == "webhook" else None
        if opts.mode == "webhook" and hook is None:
            print("! webhook недоступен, перехожу на plain")
            opts.mode = "plain"
        last = int(state["progress"].get(cid, 0))
        done = 0
        print(f"\n→ {info['name']}")
        with path.open(encoding="utf-8") as f:
            for line in f:
                rec = json.loads(line)
                if int(rec["id"]) <= last:
                    continue
                try:
                    new_id = await send_one(
                        rec, target, hook, bundle, opts, state["msgmap"]
                    )
                    if rec.get("pinned") and new_id and do_pins:
                        state["pins"].setdefault(cid, []).append(new_id)
                except discord.HTTPException as e:
                    print(f"   ! {rec['id']}: {e}")
                    if getattr(e, "status", 0) == 429:
                        await asyncio.sleep(getattr(e, "retry_after", 5))
                state["progress"][cid] = rec["id"]
                done += 1
                if done % 25 == 0:
                    print(f"   {done}...")
                    state_path.write_text(
                        json.dumps(state, ensure_ascii=False), "utf-8"
                    )
        state_path.write_text(json.dumps(state, ensure_ascii=False), "utf-8")
        if do_pins:
            for mid in state["pins"].get(cid, [])[:50]:
                try:
                    await guild.get_channel(target.id).get_partial_message(mid).pin()
                except (discord.HTTPException, AttributeError):
                    pass
        print(f"   готово: {done}")

    print("\nИмпорт завершён.")


# ---------------------------------------------------------------- entry
def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("mode", choices=["export", "import"])
    ap.add_argument("--source", type=int)
    ap.add_argument("--target", type=int)
    ap.add_argument("--bundle", type=Path)
    ap.add_argument(
        "--map", type=Path, default=HERE.parent / "MassChannelCreater" / "state.json"
    )
    ap.add_argument("--out", type=Path)
    ap.add_argument("--max-size", type=int, default=25 * 1024 * 1024)
    a = ap.parse_args()

    load_dotenv(HERE / ".env")
    load_dotenv(HERE.parent / ".env")

    def env_guild(*names: str) -> int | None:
        for name in names:
            value = os.getenv(name)
            if not value:
                continue
            try:
                return int(value)
            except ValueError:
                die(f"{name} в .env должен быть числом")
        return None

    if a.mode == "export":
        a.source = a.source or env_guild("DISCORD_SOURCE_GUILD_ID", "DISCORD_GUILD_ID")
        if not a.source:
            die("укажи --source или DISCORD_SOURCE_GUILD_ID в .env")
    else:
        a.target = a.target or env_guild("DISCORD_TARGET_GUILD_ID", "DISCORD_GUILD_ID")
        if not a.target:
            die("укажи --target или DISCORD_TARGET_GUILD_ID в .env")
        if not a.bundle:
            die("укажи --bundle <путь к бандлу>")

    intents = discord.Intents.default()
    intents.message_content = True
    client = discord.Client(intents=intents)
    done, code = False, 0

    @client.event
    async def on_ready():
        nonlocal done, code
        if done:
            return
        done = True
        try:
            if a.mode == "export":
                g = client.get_guild(a.source) or die("бот не на исходном сервере")
                out = a.out or HERE / "bundles" / str(g.id)
                print(f"EXPORT ← {g.name}")
                await do_export(g, out, a.max_size)
            else:
                g = client.get_guild(a.target) or die("бот не на целевом сервере")
                if not g.me.guild_permissions.administrator:
                    die("боту нужен Administrator на целевом сервере")
                print(f"IMPORT → {g.name}")
                await do_import(g, a.bundle, a.map, a)
        except Exception as e:
            print(f"[!] {type(e).__name__}: {e}")
            code = 1
        finally:
            await client.close()

    client.run(token())
    sys.exit(code)


if __name__ == "__main__":
    main()
