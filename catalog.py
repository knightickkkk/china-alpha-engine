"""CHN discovery and expression screening. Never use a guessed universe."""

import ast
import re
from functools import lru_cache
import json
import math
import random
import time
from collections import Counter

from brain import DEFAULT_CONFIG, Rejected, fingerprint


def options(body):
    post = body["actions"]["POST"]
    specs = post.get("settings", {}).get("children", {}).copy()
    for item in post.get("type", {}).get("choices", []):
        if isinstance(item, dict) and item.get("value") == "REGULAR":
            specs.update(item.get("settings", {}).get("children", {}))

    def values(key):
        v = specs[key]["choices"]["instrumentType"]["EQUITY"]["region"]["CHN"]
        return [c["value"] for c in v]

    return [
        (u, int(d), values("neutralization"))
        for u in values("universe")
        for d in values("delay")
    ]


def pages(client, path, params):
    offset = 0
    while True:
        obj = client.read(path, params=dict(params, offset=offset, limit=50))
        page = obj["results"]
        if not page:
            if offset < obj.get("count", 0):
                raise ValueError("Incomplete page")
            break
        yield from page
        offset += len(page)
        if offset >= obj.get("count", offset + int(len(page) == 50)):
            break
        if offset >= 10000:
            raise ValueError("Offset limit reached")


def save_json(path, obj):
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(obj, ensure_ascii=False), encoding="utf8")
    tmp.replace(path)


def discover(client, out, weights, refresh=False):
    scopes = options(client.read("/simulations", method="OPTIONS"))
    operators = client.read("/operators")
    if isinstance(operators, dict):
        operators = operators["results"]
    ops = {o["name"]: o.get("definition", o["name"]) for o in operators}
    if not scopes or not ops:
        raise ValueError("Empty CHN options or operator catalogue")
    save_json(out / "china_operators.json", operators)
    catalogs = {}
    for u, d, neuts in scopes:
        scope = dict(instrumentType="EQUITY", region="CHN", delay=d, universe=u)
        tag = f"{u}-D{d}"
        fields = {}
        cache = out / f"fields-{tag}.json"
        if (
            not refresh
            and cache.exists()
            and time.time() - cache.stat().st_mtime < 86400
        ):
            prior = json.loads(cache.read_text(encoding="utf8"))
            if (
                prior.get("complete")
                and prior.get("weights") == weights
                and prior["scope"] == scope
            ):
                prior["neuts"] = neuts
                catalogs[tag] = prior
                print(tag, "cached fields", len(prior["fields"]), flush=True)
                continue
        complete = True
        try:
            datasets = list(pages(client, "/data-sets", scope))
        except (RuntimeError, Rejected) as exc:
            print(tag, exc)
            continue
        save_json(out / f"datasets-{tag}.json", datasets)
        for idx, dataset in enumerate(datasets):
            if idx % 10 == 0:
                print(tag, "dataset", idx + 1, "of", len(datasets), flush=True)
            ds = dataset["id"]
            try:
                for f in pages(client, "/data-fields", {**scope, "dataset.id": ds}):
                    f["source"] = ds
                    f["weight"] = float(
                        weights.get(ds, dataset.get("multiplier") or 1)
                    ) * float(
                        weights.get(
                            f"CHN-D{d}", dataset.get("regionDelayMultiplier") or 1
                        )
                    )
                    fields[f["id"]] = f
            except (Rejected, RuntimeError, ValueError, TypeError) as exc:
                complete = False
                print("Incomplete dataset", tag, ds, str(exc)[:120], flush=True)
        print(tag, len(fields), "fields", len(datasets), "datasets", flush=True)
        if fields:
            catalogs[tag] = dict(
                scope=scope,
                neuts=neuts,
                fields=fields,
                complete=complete,
                weights=weights,
            )
            save_json(out / f"fields-{tag}.json", catalogs[tag])
    if not catalogs:
        raise ValueError("No verified CHN fields. Check BRAIN access.")
    return catalogs, ops


class Sampler:
    def __init__(self, cats, usage=None):
        self.cats = cats
        self.used = Counter(usage or {})
        self.groups = {}
        for tag, cat in cats.items():
            for name, f in cat["fields"].items():
                if f["type"] in ("MATRIX", "VECTOR"):
                    self.groups.setdefault((tag, f["source"]), []).append(name)
        if not self.groups:
            raise ValueError("No numeric fields")
        self.keys = list(self.groups)
        self.weights = [
            max(0.01, min(100, cats[t]["fields"][names[0]]["weight"]))
            for (t, _), names in self.groups.items()
        ]
        self.visits = Counter()

    def pick(self, tag=None):
        indices = [i for i, k in enumerate(self.keys) if not tag or k[0] == tag]
        if random.random() < 0.35:
            i = min(random.sample(indices, len(indices)), key=lambda i: self.visits[i])
        else:
            i = random.choices(
                indices,
                weights=[
                    self.weights[i] / math.sqrt(1 + self.visits[i]) for i in indices
                ],
            )[0]
        self.visits[i] += 1
        t, ds = self.keys[i]
        choices = self.groups[t, ds]
        name = min(
            random.sample(choices, min(32, len(choices))), key=lambda n: self.used[t, n]
        )
        self.used[t, name] += 1
        return t, name


@lru_cache(maxsize=512)
def signature(name, definition):
    """Read the active account's function form, including named options."""
    special = {
        "bucket": 'bucket(x, range="", buckets="", skipBoth=false, NaNGroup=false)',
        "ts_backfill": "ts_backfill(x, lookback, k=1)",
    }
    fallback = {
        "rank": "x, rate=2",
        "vec_avg": "x",
        "ts_rank": "x,d,constant=0",
        "ts_mean": "x,d",
        "ts_delta": "x,d",
        "ts_std_dev": "x,d",
        "to_nan": "x,value=0,reverse=false",
    }
    if name in {"less", "less_equal", "greater", "greater_equal", "equal", "not_equal"}:
        return ("x", "y"), (), False
    match = re.search(
        r"\b" + re.escape(name) + r"\s*\(([^()]*)\)",
        special.get(name, definition or ""),
    )
    args = match.group(1) if match else fallback.get(name)
    if args is None:
        raise ValueError("No usable signature")
    required = []
    optional = []
    for token in args.replace("...", "").replace("..", "").split(","):
        token = token.strip()
        if not token:
            continue
        key = token.split("=")[0].strip()
        (optional if "=" in token else required).append(key)
    return (
        tuple(required),
        tuple(optional),
        ".." in args or name in {"add", "multiply", "min", "max"},
    )


def validate_call(node, ops):
    name = node.func.id
    required, optional, variadic = signature(name, ops[name])
    if len(node.args) < len(required) or (
        not variadic and len(node.args) > len(required)
    ):
        raise ValueError("Pass required arguments positionally and options by name")
    keys = [k.arg for k in node.keywords]
    if len(set(keys)) != len(keys) or not set(keys) <= set(optional):
        raise ValueError("Unknown or repeated keyword")
    if name == "bucket" and len({"range", "buckets"} & set(keys)) != 1:
        raise ValueError("Choose one bucket definition")


def candidate(tag, idea, cats, ops, lane):
    cat = cats[tag]
    expr = idea["expression"].strip()
    if len(expr) > 1500:
        raise ValueError("Expression too long")
    tree = ast.parse(expr, mode="eval")
    fields = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            if not isinstance(node.func, ast.Name) or node.func.id not in ops:
                raise ValueError("Unknown operator")
            validate_call(node, ops)
        elif isinstance(node, ast.Name):
            if node.id in cat["fields"]:
                fields.add(node.id)
            elif node.id not in ops and node.id not in (
                "industry",
                "sector",
                "subindustry",
                "market",
                "true",
                "false",
            ):
                raise ValueError("Unknown field")
        elif not isinstance(
            node,
            (
                ast.Expression,
                ast.Load,
                ast.Constant,
                ast.keyword,
                ast.BinOp,
                ast.UnaryOp,
                ast.Compare,
                ast.operator,
                ast.unaryop,
                ast.cmpop,
            ),
        ):
            raise ValueError("Expected one Fast Expression")
    if not fields or cat["scope"]["region"] != "CHN":
        raise ValueError("Expected CHN fields")
    settings = {**DEFAULT_CONFIG["defaults"], **cat["scope"]}
    for key in (
        "neutralization",
        "decay",
        "truncation",
        "maxTrade",
        "nanHandling",
        "pasteurization",
    ):
        if key in idea:
            settings[key] = idea[key]
    if (
        settings["neutralization"] not in cat["neuts"]
        or not isinstance(settings["decay"], int)
        or not 0 <= settings["decay"] <= 512
        or not 0 < settings["truncation"] <= 1
    ):
        raise ValueError("Invalid settings")
    if any(
        settings.get(k, "OFF") not in ("ON", "OFF")
        for k in ["maxTrade", "nanHandling", "pasteurization"]
    ):
        raise ValueError("Invalid switch")
    payload = dict(type="REGULAR", settings=settings, regular=expr)
    return dict(
        key=fingerprint(payload),
        state="Ready",
        tag=tag,
        lane=lane,
        payload=payload,
        fields=sorted(fields),
        datasets=sorted({cat["fields"][n]["source"] for n in fields}),
        catalog_verified=True,
        description=str(idea["description"]),
        parent=idea.get("parent", ""),
        status="PENDING",
    )


def reserve(sampler, ops):
    tag, n = sampler.pick()
    cat = sampler.cats[tag]
    f = cat["fields"][n]
    x = f"vec_avg({n})" if f["type"] == "VECTOR" else n
    window = random.choice([10, 20, 40, 60, 120, 250])
    form, reason = random.choice(
        [
            ("ts_delta", "change"),
            ("ts_mean", "persistent level"),
            ("ts_rank", "historical percentile"),
            ("ts_std_dev", "instability"),
        ]
    )
    sign = random.choice(["", "-"])
    expr = f"{sign}rank({form}({x}, {window}))"
    desc = f"Idea — Test whether {'lower' if sign else 'higher'} {reason} predicts relative returns. Data — {n}: {f.get('description', '')}. Operators — {form} measures {reason} over {window} sessions and rank compares stocks."
    return candidate(
        tag,
        dict(
            expression=expr,
            description=desc,
            neutralization=random.choice(cat["neuts"]),
            decay=random.choice([4, 8, 12, 16, 20, 30]),
            truncation=random.choice([0.04, 0.06, 0.08]),
        ),
        sampler.cats,
        ops,
        "reserve",
    )
