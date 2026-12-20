#!/usr/bin/env python3
"""
MassChannelCreater — строит структуру сервера из server.yaml или из бандла ServerCloner.

  python main.py                                  # dry-run из server.yaml
  python main.py --apply
  python main.py --from-bundle ../ServerCloner/bundles/123 --guild 456 --apply
"""

from __future__ import annotations
import argparse, asyncio, json, os, sys
from dataclasses import dataclass, field
from pathlib import Path
import discord, yaml
from dotenv import load_dotenv

HERE = Path(__file__).resolve().parent
PAUSE, REASON = 0.7, "scaffold"
STATE_PATH = HERE / "state.json"


class BuildError(Exception):
    pass


def die(m):
    raise BuildError(m)


def save_state(st):
    STATE_PATH.write_text(json.dumps(st, ensure_ascii=False, indent=2), "utf-8")


@dataclass
class Ctx:
    cfg: dict
    guild: discord.Guild
    state: dict
    roles: dict = field(default_factory=dict)
    objects: dict = field(default_factory=dict)
    errors: list = field(default_factory=list)

    def fail(self, label, exc):
        self.errors.append(f"{label}: {exc}")
        print(f"    ! {label}: {exc}")


def expand(names, cfg, seen=()):
    out = []
    for n in names or []:
        if isinstance(n, int):
            out.append(n)
        elif n in cfg.get("perm_sets", {}):
            if n in seen:
                die(f"цикл в perm_sets: {n}")
            out += expand(cfg["perm_sets"][n], cfg, seen + (n,))
        else:
            out.append(n)
    return out


def perms(names, cfg):
    p = discord.Permissions.none()
    for n in expand(names, cfg):
        if isinstance(n, int):
            p.value |= n
            continue
        if n not in discord.Permissions.VALID_FLAGS:
            die(f"неизвестное право: {n}")
        p.update(**{n: True})
    return p


def merge(a, b):
    out = {
        k: {"allow": list(v.get("allow", [])), "deny": list(v.get("deny", []))}
        for k, v in a.items()
    }
    for k, v in (b or {}).items():
        t = out.setdefault(k, {"allow": [], "deny": []})
        for f in ("allow", "deny"):
            t[f] = list(dict.fromkeys(t[f] + list(v.get(f, []))))
    return out


def preset(cfg, name, stack=()):
    if name not in cfg.get("presets", {}):
        die(f"нет пресета: {name}")
    if name in stack:
        die(f"цикл в пресетах: {name}")
    p = cfg["presets"][name] or {}
    base = preset(cfg, p["extends"], stack + (name,)) if p.get("extends") else {}
    return merge(base, {k: v for k, v in p.items() if k != "extends"})


def overwrites(spec, ctx):
    data = preset(ctx.cfg, spec["preset"]) if spec.get("preset") else {}
    data = merge(data, spec.get("overwrites"))
    out = {}
    for name, fl in data.items():
        target = ctx.guild.default_role if name == "@everyone" else ctx.roles.get(name)
        if target is None:
            continue  # роль из бандла могла не перенестись — молча пропускаем
        out[target] = discord.PermissionOverwrite.from_pair(
            perms(fl.get("allow"), ctx.cfg), perms(fl.get("deny"), ctx.cfg)
        )
    return out


def validate(cfg):
    for r in cfg["roles"]:
        perms(r.get("permissions"), cfg)
    perms(cfg.get("everyone", {}).get("permissions"), cfg)
    for name in cfg.get("presets", {}):
        for fl in preset(cfg, name).values():
            perms(fl.get("allow"), cfg)
            perms(fl.get("deny"), cfg)


def make_tags(spec):
    tags = []
    for t in spec.get("tags", []):
        emoji = t.get("emoji")
        if not emoji:
            e = None
        elif str(emoji).startswith("<"):
            e = discord.PartialEmoji.from_str(str(emoji))
        else:
            e = discord.PartialEmoji(name=str(emoji))
        tags.append(
            discord.ForumTag(
                name=t["name"], emoji=e, moderated=bool(t.get("moderated"))
            )
        )
    return tags


def effective(cat_spec, spec):
    s = dict(spec)
    if not s.get("preset") and cat_spec.get("preset"):
        s["preset"] = cat_spec["preset"]
    return s


# ------------------------------------------------------- бандл → внутренний cfg
def bundle_to_cfg(bundle: Path, guild_id: int) -> dict:
    s = json.loads((bundle / "structure.json").read_text("utf-8"))
    gid = s["guild"]["id"]
    rk = lambda i: f"role_{i}"
    ck = lambda i: f"chan_{i}"

    everyone = {"permissions": [0]}
    roles, order = [], []
    for r in sorted(s["roles"], key=lambda x: x["position"]):
        if r["id"] == gid:
            everyone = {"permissions": [r["permissions"]]}
            continue
        if r["managed"]:
            continue
        roles.append(
            {
                "key": rk(r["id"]),
                "name": r["name"],
                "color": None if r["color"] == "#000000" else r["color"],
                "hoist": r["hoist"],
                "mentionable": r["mentionable"],
                "permissions": [r["permissions"]],
            }
        )
        order.append(rk(r["id"]))
    order.reverse()

    def ow(ch):
        return {
            ("@everyone" if o["id"] == gid else rk(o["id"])): {
                "allow": [o["allow"]],
                "deny": [o["deny"]],
            }
            for o in ch["overwrites"]
            if o["kind"] == "role"
        }

    def node(c):
        n = {
            "key": ck(c["id"]),
            "name": c["name"],
            "type": c["type"],
            "overwrites": ow(c),
        }
        if c.get("topic"):
            n["topic"] = c["topic"]
        if c.get("slowmode"):
            n["slowmode"] = c["slowmode"]
        if c["type"] == "voice":
            n["user_limit"] = c.get("user_limit", 0)
        if c["type"] == "forum":
            n["tags"] = [
                {"name": t["name"], "emoji": t["emoji"], "moderated": t["moderated"]}
                for t in c.get("tags", [])
            ]
        return n

    cats = sorted(
        [c for c in s["channels"] if c["type"] == "category"],
        key=lambda c: c["position"],
    )
    categories = []
    for cat in cats:
        kids = sorted(
            [c for c in s["channels"] if c.get("parent_id") == cat["id"]],
            key=lambda c: c["position"],
        )
        categories.append(
            {
                "key": ck(cat["id"]),
                "name": cat["name"],
                "overwrites": ow(cat),
                "channels": [node(c) for c in kids],
            }
        )
    orphans = [
        c for c in s["channels"] if c["type"] != "category" and not c.get("parent_id")
    ]
    if orphans:
        categories.append(
            {
                "key": "__root__",
                "name": "(без категории)",
                "virtual": True,
                "channels": [
                    node(c) for c in sorted(orphans, key=lambda c: c["position"])
                ],
            }
        )

    g = s["guild"]
    return {
        "guild_id": guild_id,
        "perm_sets": {},
        "presets": {},
        "community": "COMMUNITY" in g.get("features", []),
        "community_rules_key": ck(g["rules_channel_id"])
        if g.get("rules_channel_id")
        else None,
        "community_updates_key": ck(g["public_updates_channel_id"])
        if g.get("public_updates_channel_id")
        else None,
        "system_channel_key": ck(g["system_channel_id"])
        if g.get("system_channel_id")
        else None,
        "everyone": everyone,
        "role_order": order,
        "roles": roles,
        "categories": categories,
    }


# ---------------------------------------------------------------- движок
async def ensure_role(ctx, spec, apply):
    g, st = ctx.guild, ctx.state
    role = g.get_role(st["roles"].get(spec["key"], 0)) or discord.utils.get(
        g.roles, name=spec["name"]
    )
    if role is not None and role.managed:
        print(f"  = {spec['name']} (managed)")
        return role
    kw = dict(
        name=spec["name"],
        permissions=perms(spec.get("permissions"), ctx.cfg),
        colour=discord.Colour.from_str(spec["color"])
        if spec.get("color")
        else discord.Colour.default(),
        hoist=bool(spec.get("hoist")),
        mentionable=bool(spec.get("mentionable")),
        reason=REASON,
    )
    if role is None:
        print(f"  + роль {spec['name']}")
        if apply:
            role = await g.create_role(**kw)
            await asyncio.sleep(PAUSE)
    else:
        print(f"  ~ роль {spec['name']}")
        if apply:
            await role.edit(**kw)
    if role is not None:
        st["roles"][spec["key"]] = role.id
        if apply:
            save_state(st)
    return role


async def reorder_roles(ctx, cfg):
    guild = ctx.guild
    fresh = {r.id: r for r in await guild.fetch_roles()}
    order = [
        ctx.roles[k]
        for k in cfg["role_order"]
        if ctx.roles.get(k) and ctx.roles[k].id in fresh
    ]
    if not order:
        return
    top = max(max(fresh[r.id].position for r in order), len(order))
    try:
        await guild.edit_role_positions({r: top - i for i, r in enumerate(order)})
        print("  порядок ролей выставлен")
    except discord.HTTPException as e:
        print(f"  ! порядок ролей не изменён: {e} (косметика, иду дальше)")


async def ensure_category(ctx, spec, apply, position):
    key = spec["key"]
    if key in ctx.objects:
        return ctx.objects[key]
    if spec.get("virtual"):
        ctx.objects[key] = None
        return None
    g, st = ctx.guild, ctx.state
    cat = g.get_channel(st["channels"].get(key, 0)) or discord.utils.get(
        g.categories, name=spec["name"]
    )
    if cat is None:
        print(f"+ категория {spec['name']}")
        if apply:
            cat = await g.create_category(
                spec["name"],
                overwrites=overwrites(spec, ctx),
                position=position,
                reason=REASON,
            )
            await asyncio.sleep(PAUSE)
            st["channels"][key] = cat.id
            save_state(st)
    else:
        print(f"~ категория {spec['name']}")
        if apply:
            await cat.edit(
                name=spec["name"], overwrites=overwrites(spec, ctx), reason=REASON
            )
    ctx.objects[key] = cat
    return cat


async def ensure_channel(ctx, cat, cat_spec, spec, apply):
    key = spec["key"]
    if key in ctx.objects:
        return ctx.objects[key]
    g, st = ctx.guild, ctx.state
    spec = effective(cat_spec, spec)
    ch = g.get_channel(st["channels"].get(key, 0)) or discord.utils.get(
        g.channels, name=spec["name"]
    )
    kind = spec.get("type", "text")
    if ch is None:
        print(f"    + {kind:5} {spec['name']}")
        if apply:
            common = dict(category=cat, overwrites=overwrites(spec, ctx), reason=REASON)
            if kind == "voice":
                ch = await g.create_voice_channel(
                    spec["name"], user_limit=spec.get("user_limit", 0), **common
                )
            elif kind == "forum":
                ch = await g.create_forum(
                    spec["name"],
                    topic=spec.get("topic"),
                    available_tags=make_tags(spec),
                    **common,
                )
            elif kind == "stage":
                ch = await g.create_stage_channel(
                    spec["name"], topic=spec.get("topic"), **common
                )
            else:
                ch = await g.create_text_channel(
                    spec["name"],
                    topic=spec.get("topic"),
                    news=(kind == "news"),
                    slowmode_delay=spec.get("slowmode", 0),
                    **common,
                )
            await asyncio.sleep(PAUSE)
            st["channels"][key] = ch.id
            save_state(st)
    else:
        print(f"    ~ {kind:5} {spec['name']}")
        if apply:
            edit = dict(name=spec["name"], reason=REASON)
            if not spec.get("virtual"):
                edit["category"] = cat
            if kind not in ("voice", "stage"):
                edit["topic"] = spec.get("topic")
            await ch.edit(**edit)
            await ch.edit(overwrites=overwrites(spec, ctx))
            if kind in ("text", "news"):
                await ch.edit(slowmode_delay=spec.get("slowmode", 0))
    ctx.objects[key] = ch
    return ch


def find_spec(cfg, key):
    for cat in cfg["categories"]:
        for ch in cat.get("channels", []):
            if ch["key"] == key:
                return cat, ch
    return None, None


async def ensure_community(ctx, apply):
    cfg = ctx.cfg
    if not cfg.get("community"):
        return
    if "COMMUNITY" in ctx.guild.features:
        print("= Community уже включён")
        return
    rk, uk = cfg.get("community_rules_key"), cfg.get("community_updates_key")
    if not (rk and uk):
        print("! нет каналов rules/updates — включи Community вручную")
        return
    made = {}
    for key in (rk, uk):
        cat_spec, ch_spec = find_spec(cfg, key)
        if cat_spec is None:
            return
        cat = await ensure_category(
            ctx, cat_spec, apply, cfg["categories"].index(cat_spec)
        )
        made[key] = await ensure_channel(ctx, cat, cat_spec, ch_spec, apply)
    if not apply:
        return
    await ctx.guild.edit(
        verification_level=discord.VerificationLevel.medium,
        explicit_content_filter=discord.ContentFilter.all_members,
        reason=REASON,
    )
    await ctx.guild.edit(
        community=True,
        rules_channel=made[rk],
        public_updates_channel=made[uk],
        reason=REASON,
    )
    await asyncio.sleep(PAUSE)
    print("  Community включён")


async def build(guild, cfg, apply):
    validate(cfg)
    st = (
        json.loads(STATE_PATH.read_text("utf-8"))
        if STATE_PATH.exists()
        else {"roles": {}, "channels": {}}
    )
    ctx = Ctx(cfg, guild, st)
    if not guild.me.guild_permissions.administrator:
        die("боту нужен Administrator")

    print("\nроли:")
    if apply:
        await guild.default_role.edit(
            permissions=perms(cfg["everyone"]["permissions"], cfg), reason=REASON
        )
    for spec in cfg["roles"]:
        try:
            ctx.roles[spec["key"]] = await ensure_role(ctx, spec, apply)
        except discord.HTTPException as e:
            ctx.fail(f"роль {spec['name']}", e)
    if apply:
        await reorder_roles(ctx, cfg)

    print("\ncommunity:")
    try:
        await ensure_community(ctx, apply)
    except discord.HTTPException as e:
        ctx.fail("Community", e)

    print("\nканалы:")
    for i, cat_spec in enumerate(cfg["categories"]):
        try:
            cat = await ensure_category(ctx, cat_spec, apply, i)
        except discord.HTTPException as e:
            ctx.fail(f"категория {cat_spec['name']}", e)
            cat = None
        if apply and cat is None and not cat_spec.get("virtual"):
            print("    (вложенные пропущены)")
            continue
        for ch_spec in cat_spec.get("channels", []):
            try:
                await ensure_channel(ctx, cat, cat_spec, ch_spec, apply)
            except discord.HTTPException as e:
                ctx.fail(f"канал {ch_spec['name']}", e)

    if apply:
        try:
            sys_key = cfg.get("system_channel_key")
            sys_ch = (
                guild.get_channel(st["channels"].get(sys_key, 0)) if sys_key else None
            )
            await guild.edit(
                system_channel=sys_ch,
                afk_channel=None,
                default_notifications=discord.NotificationLevel.only_mentions,
                reason=REASON,
            )
        except discord.HTTPException as e:
            ctx.fail("настройки сервера", e)
        save_state(st)

    mode = "APPLY" if apply else "DRY-RUN"
    if ctx.errors:
        print(f"\nготово ({mode}) с ошибками: {len(ctx.errors)}")
        for e in ctx.errors:
            print("  -", e)
    else:
        print(f"\nготово ({mode}), ошибок нет")
    return len(ctx.errors)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--config", default=str(HERE / "server.yaml"))
    ap.add_argument("--from-bundle", type=Path)
    ap.add_argument("--guild", type=int)
    a = ap.parse_args()
    load_dotenv(HERE / ".env")
    load_dotenv(HERE.parent / ".env")
    try:
        tok = os.getenv("DISCORD_TOKEN") or die("нет DISCORD_TOKEN в .env")

        guild_id = a.guild
        if guild_id is None and os.getenv("DISCORD_GUILD_ID"):
            try:
                guild_id = int(os.environ["DISCORD_GUILD_ID"])
            except ValueError:
                die("DISCORD_GUILD_ID в .env должен быть числом")

        if a.from_bundle:
            if not guild_id:
                die("с --from-bundle нужен --guild или DISCORD_GUILD_ID в .env")
            cfg = bundle_to_cfg(a.from_bundle, guild_id)
        else:
            cfg = yaml.safe_load(Path(a.config).read_text("utf-8"))
            if guild_id:
                cfg["guild_id"] = guild_id
            elif not cfg.get("guild_id"):
                die("не задан ID сервера: укажи DISCORD_GUILD_ID в .env или --guild")
    except BuildError as e:
        sys.exit(f"[!] {e}")

    client = discord.Client(intents=discord.Intents.default())
    done, code = False, 0

    @client.event
    async def on_ready():
        nonlocal done, code
        if done:
            return
        done = True
        guild = client.get_guild(int(cfg["guild_id"]))
        if guild is None:
            print("[!] бот не на этом сервере")
            code = 1
            await client.close()
            return
        print(f"{'APPLY' if a.apply else 'DRY-RUN'} → {guild.name}")
        try:
            code = 1 if await build(guild, cfg, a.apply) else 0
        except BuildError as e:
            print(f"[!] {e}")
            code = 1
        finally:
            await client.close()

    client.run(tok)
    sys.exit(code)


if __name__ == "__main__":
    main()
