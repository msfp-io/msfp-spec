"""Checks of the groups part (groups 2, 3, 8): the suite, already paired
with the server, joins a group of the server's through group-join with a
--group-code; the server's operator accepts; the server's list, its
group-sync and group-push, and the suite leaving."""

import hashlib
import hmac
import json
import os
import time

from . import ed25519
from .wire import b64u, dumps, is_int, parse_code_group, unb64u

EVENT_LABEL = b"msfp-group-event-1\n"
MAIL_LABEL = b"msfp-group-mail-1\n"
JOIN_LABEL = b"msfp-group-join-1\n"
MAX_PAYLOAD = 4096
SYNC_WAIT = 13 * 60    # GR21: a server calls group-sync every 10 minutes, give or take a fifth (groups 6)


class GroupFault(ValueError):
    pass


def join_proof(secret, pub):
    """Groups 8.4: HMAC-SHA256 keyed with the code's secret over the label and the caller's key."""
    return b64u(hmac.new(secret, JOIN_LABEL + pub, hashlib.sha256).digest())


def read_envelope(env, group=None):
    """An event envelope (groups 3.1, 3.2) as (id, payload dict, payload bytes);
    raises GroupFault with why it wouldn't be kept."""
    if not isinstance(env, dict) or not isinstance(env.get("event"), str) or not isinstance(env.get("signature"), str):
        raise GroupFault("an envelope without event and signature strings: %r" % (str(env)[:80],))
    raw = unb64u(env["event"])
    sig = unb64u(env["signature"], 64)
    if raw is None or sig is None:
        raise GroupFault("event or signature isn't base64url (signature of 64 bytes)")
    if len(raw) > MAX_PAYLOAD:
        raise GroupFault("a payload of %d bytes, over 4,096" % len(raw))
    try:
        p = json.loads(raw)
    except ValueError as e:
        raise GroupFault("a payload that isn't JSON: %s" % e)
    if not isinstance(p, dict):
        raise GroupFault("a payload that isn't an object")
    for f, t in (("type", str), ("signer", str), ("member", str), ("seq", int), ("date", int)):
        if not isinstance(p.get(f), t) or isinstance(p.get(f), bool):
            raise GroupFault("a %s payload without %s as %s" % (p.get("type"), f, t.__name__))
    if p["seq"] < 1:
        raise GroupFault("seq %d (from 1)" % p["seq"])
    signer = unb64u(p["signer"], 32)
    if signer is None or unb64u(p["member"], 32) is None:
        raise GroupFault("signer or member isn't base64url of 32 bytes")
    if not ed25519.verify_strict(signer, EVENT_LABEL + raw, sig):
        raise GroupFault("the %s event's signature doesn't verify under its signer (groups 3.1)" % p["type"])
    eid = b64u(hashlib.sha256(raw).digest())
    if p["type"] == "founded":
        if "group" in p:
            raise GroupFault("founded carries group (groups 3.1: absent in founded only)")
        if group is not None and eid != group:
            raise GroupFault("a founded whose ID %s isn't the group's %s" % (eid, group))
    elif group is not None and p.get("group") != group:
        raise GroupFault("a %s event of group %r, not %s" % (p["type"], p.get("group"), group))
    return eid, p, raw


# ---- proposal 20 (groups 3.2, 3.7): overflow, checkpoints, lines ---------------------------

def overflow_day(member, group, envelopes):
    """Groups 3.2: the earliest UTC day the member's events prove overflow
    on (more than 100 of one day, or more than 10 profiles; checkpoint and
    left left out), each signed with the member's key (its member ID: no
    rotation here); None when they prove none."""
    all_, profiles, seen = {}, {}, set()
    for env in envelopes:
        try:
            eid, p, _ = read_envelope(env, group)
        except GroupFault:
            continue
        if p["member"] != member or p["signer"] != member or eid in seen:
            continue
        seen.add(eid)
        if p["type"] in ("checkpoint", "left"):
            continue
        day = time.strftime("%Y-%m-%d", time.gmtime(p["date"]))
        all_[day] = all_.get(day, 0) + 1
        if p["type"] == "profile":
            profiles[day] = profiles.get(day, 0) + 1
    days = sorted(d for d, n in all_.items() if n > 100 or profiles.get(d, 0) > 10)
    return days[0] if days else None


def covered_hash(ids):
    """Groups 3.7: SHA-256 of the covered events' IDs, 32 bytes each, in order."""
    return b64u(hashlib.sha256(b"".join(unb64u(i, 32) for i in ids)).digest())


def read_checkpoints(envelopes, group, owner):
    """The checkpoints signed by the owner (at every ownerSeq here), as
    (id, ownerSeq, {member: watermark})."""
    out = []
    for env in envelopes:
        try:
            eid, p, _ = read_envelope(env, group)
        except GroupFault:
            continue
        wm = p.get("watermarks")
        if p["type"] != "checkpoint" or p["signer"] != owner or p["member"] != owner \
                or not isinstance(p.get("ownerSeq"), int) or not isinstance(wm, dict):
            continue
        out.append((eid, p["ownerSeq"], {m: v for m, v in wm.items() if isinstance(v, int) and v >= 1}))
    return out


def lines_of(cps):
    """Groups 3.7: each member's line, the highest watermark any checkpoint gives it."""
    lines = {}
    for _, _, wm in cps:
        for m, v in wm.items():
            lines[m] = max(lines.get(m, 0), v)
    return lines


def selected_of(cps):
    """Groups 3.7: the highest ownerSeq, then the lowest ID."""
    return min(cps, key=lambda c: (-c[1], c[0]))[0] if cps else None


def owner_proofs(cps):
    """Groups 3.7: pairs that prove the owner misbehaved, as (kind, [id, id]) sorted."""
    out = []
    for i, a in enumerate(cps):
        for b in cps[i + 1:]:
            pair = sorted([a[0], b[0]])
            if a[1] == b[1]:
                out.append(("equivocation", pair))
                continue
            lo, hi = (a, b) if a[1] < b[1] else (b, a)
            if any(m in lo[2] and v < lo[2][m] for m, v in hi[2].items()):
                out.append(("regression", pair))
    return sorted(out)


class GroupChecks:
    """Mixed into Suite."""

    def group_on(self):
        return bool(getattr(self.a, "group_code", None))

    def sign_event(self, payload, key=None):
        raw = dumps(payload)
        key = key or self.key
        return {"event": b64u(raw), "signature": b64u(key.sign(EVENT_LABEL + raw))}, b64u(hashlib.sha256(raw).digest())

    def group_call(self, name, body, key=None):
        return self.client.call(name, body, key=key)

    def not_heard(self, a):
        """Groups 8's 404 to a caller not heard for a group: the plain 404 of
        core 6.4, or, since the caller is a paired peer, core 6.6's signed
        not-found? The spec reads both ways; the suite takes either."""
        from .checks import Fail
        if a.status != 404:
            raise Fail("got %s; expected a 404" % a.short())
        if a.signed:
            self.answers.append(a)
            if a.problem_type() != "not-found":
                raise Fail("a signed 404 of type %r, not not-found" % a.problem_type())
        if not getattr(self, "_noted_heard", False):
            self._noted_heard = True
            self.note_unclear("groups 8, core 6.4, 6.6", "a paired peer not heard for a group: groups 8 says the 404 "
                              "of core 6.4 (plain), core 6.6 signs every refusal to a key heard as a peer's. This "
                              "server sends it %s; the suite takes either" % ("signed" if a.signed else "plain"))
        return "%s 404" % ("signed" if a.signed else "plain")

    def server_have(self, gid):
        from .checks import Fail
        a = self.group_call("group-sync", {"group": gid, "have": {}})
        self.signed(a, 200)
        h = a.json.get("have")
        if not isinstance(h, dict):
            raise Fail("group-sync's answer has no have object (groups 8.1)")
        return h, a

    def sync_pages(self, gid, body, limit=50):
        """group-sync, going on while more is true (groups 8.1): the request
        again with after set to the answer's next. The answers, until more
        is false, an answer isn't a signed 200 or has no usable next, an
        answer repeats an event, or limit pages. The checks of the paging
        itself are GR19's and GR20's; here, a reader of the whole list."""
        answers, seen = [], set()
        req = dict(body)
        while len(answers) < limit:
            a = self.group_call("group-sync", req)
            if a.status != 200 or not a.signed or not isinstance(a.json, dict):
                break
            answers.append(a)
            ids = set()
            for env in a.json.get("events") or []:
                try:
                    ids.add(read_envelope(env, gid)[0])
                except GroupFault:
                    pass
            if ids & seen:
                break
            seen |= ids
            nxt = a.json.get("next")
            if a.json.get("more") is not True or not isinstance(nxt, str) or not nxt:
                break
            req = dict(body, after=nxt)
        return answers

    def sync_events(self, gid, body):
        """The envelopes of every page of a group-sync (sync_pages)."""
        return [env for a in self.sync_pages(gid, body) for env in a.json.get("events") or []]

    def group_checks(self):
        if not self.group_on():
            self.skip("GR1", "groups 2", "the group checks", "give --group-code (a code of a group the server's operator made)")
            return
        from .checks import Fail, Skip
        c = self.client
        st = {}

        def code():
            key, secret, expiry, address, group, name = parse_code_group(self.a.group_code, self.allow_http)
            if group is None:
                raise Fail("--group-code carries no group (core 5.1 flag): it's a code for a pairing by hand")
            if key != self.code[0]:
                raise Fail("--group-code holds another key than --code: it must be the same server's")
            st.update(secret=secret, group=b64u(group), name=name)
            return "group %s, named %r" % (b64u(group), name)
        if not self.check("GR1", "groups 2; core 5.1", "the group code reads, with the group's ID and name", code):
            return
        gid, secret = st["group"], st["secret"]
        hashed = b64u(hashlib.sha256(secret).digest())

        def not_member_sync():
            return self.not_heard(self.group_call("group-sync", {"group": gid, "have": {}}))
        self.check("GR2", "groups 8; core 6.4, 6.6", "group-sync from a paired server that isn't a member: a 404",
                   not_member_sync)

        def unknown_group():
            return self.not_heard(self.group_call("group-sync", {"group": b64u(os.urandom(32)), "have": {}}))
        self.check("GR3", "groups 8; core 6.4, 6.6", "group-sync about a group the server isn't in: a 404", unknown_group)

        def wrong_proof():
            a = self.group_call("group-join", {"secretHash": hashed, "proof": join_proof(os.urandom(32), self.key.pub)})
            self.signed(a, 404)
            return "signed 404"
        self.check("GR4", "groups 8.4", "group-join with a wrong proof: a signed 404", wrong_proof)

        def unknown_code():
            other = os.urandom(32)
            a = self.group_call("group-join", {"secretHash": b64u(hashlib.sha256(other).digest()),
                                               "proof": join_proof(other, self.key.pub)})
            self.signed(a, 404)
            return "signed 404"
        self.check("GR5", "groups 8.4", "group-join with no live code of that hash: a signed 404", unknown_code)

        def join():
            a = self.group_call("group-join", {"secretHash": hashed, "proof": join_proof(secret, self.key.pub)})
            self.signed(a, 200)
            if a.json != {}:
                raise Fail("the 200 isn't {} (groups 8.4): %r" % a.body[:80])
            return "signed 200 {}"
        if not self.check("GR6", "groups 8.4", "group-join with the code: a signed 200 {}, the suite waiting", join):
            return

        def again():
            # Not through self.signed: A2 would want a problem document,
            # and core 8.2 names no type for this 409 (see the note).
            a = self.group_call("group-join", {"secretHash": hashed, "proof": join_proof(secret, self.key.pub)})
            if a.status == 404 and a.signed:
                raise Skip("a signed 404: the code is spent (it had one use), which groups 8.4 checks first; make "
                           "the group code with 2 uses or more for this check")
            if a.status != 409 or not a.signed:
                raise Fail("got %s; expected a signed 409" % a.short())
            if a.body:
                self.note_unclear("core 8.2, groups 8.4", "the 409s of group-join and group-pair are in no row of core "
                                  "8.2's table: no body, as pair's 409, or a problem document of some type? This server "
                                  "sends %r; the suite takes either" % a.body[:60])
                return "signed 409 with a body (%s)" % a.media_type
            self.note_unclear("core 8.2, groups 8.4", "the 409s of group-join and group-pair are in no row of core 8.2's "
                              "table: no body, as pair's 409, or a problem document of some type? This server sends no "
                              "body; the suite takes either")
            return "signed 409, no body"
        self.check("GR7", "groups 8.4", "group-join again while waiting: a signed 409", again)

        # The operator accepts; the server signs joined and pushes the list.
        t0 = time.time()
        me = self.key.text

        def pushed():
            return [r for r in self.peer.since(t0, call="group-push") if isinstance(r.get("json"), dict)
                    and r["json"].get("group") == gid]

        def has_joined():
            for r in pushed():
                for env in r["json"].get("events") or []:
                    try:
                        _, p, _ = read_envelope(env, gid)
                    except GroupFault:
                        continue
                    if p["type"] == "joined" and p.get("newMember") == me:
                        return True
            return False
        self.ask_operator("join-accept", "accept the group join of 'MSFP conformance suite', fingerprint %s, in the group %r"
                          % (self.key.fingerprint, st["name"]), has_joined, cid="GR8")

        def the_list():
            rs = pushed()
            if not rs:
                raise Fail("no group-push for the group came within %d s of asking the operator (groups 2, 6: the maker "
                           "signs joined and pushes the list)" % self.a.operator_timeout)
            bad = [f for r in rs for f in r["faults"]]
            if bad:
                raise Fail("; ".join(bad[:2]))
            events = {}
            for r in rs:
                for env in r["json"].get("events") or []:
                    try:
                        eid, p, raw = read_envelope(env, gid)
                    except GroupFault as e:
                        raise Fail(str(e))
                    events[eid] = p
            founded = [p for e, p in events.items() if p["type"] == "founded"]
            joined = [p for p in events.values() if p["type"] == "joined" and p.get("newMember") == me]
            if not founded:
                raise Fail("the list pushed has no founded event (the newcomer needs the whole list, groups 6)")
            if not joined:
                raise Fail("the list pushed has no joined naming this suite's key %s (groups 2)" % me)
            j = joined[0]
            if j["signer"] not in [b64u(k) for k in self.server_keys]:
                raise Fail("joined is signed by %s, not the server's key (it accepted the join)" % j["signer"])
            st["events"] = events
            return "%d event(s): %s" % (len(events), ", ".join(sorted({p["type"] for p in events.values()})))
        if not self.check("GR8", "groups 2, 3.1, 3.2, 6", "accepted, the server signs joined for the suite and pushes the "
                          "list: every envelope well formed and well signed, founded's ID the group's", the_list,
                          operator=True):
            return

        def sync():
            h, a = self.server_have(gid)
            j = a.json
            if not isinstance(j.get("events"), list) or not isinstance(j.get("mail", []), list) \
                    or not isinstance(j.get("more"), bool):
                raise Fail("group-sync's answer lacks events (array), mail (array) or more (boolean): %r" % a.body[:120])
            got = {}
            for env in j["events"]:
                try:
                    eid, p, _ = read_envelope(env, gid)
                except GroupFault as e:
                    raise Fail(str(e))
                got[eid] = p
            missing = [e for e in st["events"] if e not in got]
            if missing and not j["more"]:
                raise Fail("group-sync with an empty have lacks %d event(s) it pushed, and more is false" % len(missing))
            for p in got.values():
                if not isinstance(h.get(p["member"]), int) or h[p["member"]] < p["seq"]:
                    raise Fail("have names %r for %s, below the seq %d of an event it sent" % (h.get(p["member"]),
                                                                                              p["member"], p["seq"]))
            # Per member, seq order (groups 8.1).
            seqs = {}
            for env in j["events"]:
                _, p, _ = read_envelope(env, gid)
                if seqs.get(p["member"], 0) > p["seq"]:
                    raise Fail("events of %s out of seq order" % p["member"])
                seqs[p["member"]] = p["seq"]
            st["have"] = h
            for env in self.sync_events(gid, {"group": gid, "have": {}}):
                try:
                    eid, p, _ = read_envelope(env, gid)
                except GroupFault:
                    continue
                got.setdefault(eid, p)
            st["all"] = got
            return "%d event(s), have %s" % (len(got), json.dumps(h, sort_keys=True))
        if not self.check("GR9", "groups 8.1", "group-sync with an empty have: a signed 200 with every event, in seq "
                          "order per member, and the server's have", sync):
            return

        def sync_full():
            a = self.group_call("group-sync", {"group": gid, "have": st["have"]})
            self.signed(a, 200)
            if a.json.get("events"):
                raise Fail("%d event(s) though the suite's have names everything" % len(a.json["events"]))
            return "no events"
        self.check("GR10", "groups 8.1", "group-sync with the server's own have: no events (only what the caller lacks)",
                   sync_full, "SHOULD")

        def sync_other_checkpoint():
            a = self.group_call("group-sync", {"group": gid, "have": st["have"], "checkpoint": b64u(os.urandom(32))})
            self.signed(a, 200)
            got = set()
            for env in a.json.get("events") or []:
                try:
                    eid, _, _ = read_envelope(env, gid)
                except GroupFault as e:
                    raise Fail(str(e))
                got.add(eid)
            missing = [e for e in st["all"] if e not in got]
            if missing and not a.json.get("more"):
                raise Fail("%d event(s) of the list missing, more false: a caller whose checkpoint isn't the server's gets "
                           "each member's events from its line on, whatever have says" % len(missing))
            return "%d event(s) sent again%s" % (len(got), ", with state" if "state" in a.json else "")
        self.check("GR18", "groups 3.7, 8.1", "group-sync naming a checkpoint the server doesn't select: the events again "
                   "from each member's line, whatever have says", sync_other_checkpoint)

        def paged(body):
            """Every page of a group-sync, checked: a signed 200 each, next
            (a string of at most 256 characters) whenever more is true, state
            on the first page only, and each event once."""
            pages, seen = [], set()
            req = dict(body)
            while True:
                a = self.group_call("group-sync", req)
                self.signed(a, 200)
                j = a.json
                if pages and "state" in j:
                    raise Fail("page %d carries state: it comes with the first answer only, not with after" % (len(pages) + 1))
                for env in j.get("events") or []:
                    try:
                        eid, _, _ = read_envelope(env, gid)
                    except GroupFault as e:
                        raise Fail(str(e))
                    if eid in seen:
                        raise Fail("event %s again on page %d: after %r didn't go on after the last event sent"
                                   % (eid[:12], len(pages) + 1, req.get("after")))
                    seen.add(eid)
                pages.append(a)
                if j.get("more") is not True:
                    break
                nxt = j.get("next")
                if not isinstance(nxt, str) or not nxt or len(nxt) > 256:
                    raise Fail("more is true and next is %r: it must be a string of at most 256 characters" % (nxt,))
                if len(pages) >= 50:
                    raise Fail("more is still true after 50 pages")
                req = dict(body, after=nxt)
            return pages, seen

        def pages_check():
            pages, seen = paged({"group": gid, "have": {}})
            missing = [e for e in st["events"] if e not in seen]
            if missing:
                raise Fail("the pages lack %d event(s) of the list pushed" % len(missing))
            other, _ = paged({"group": gid, "have": st["have"], "checkpoint": b64u(os.urandom(32))})
            st["paged"] = seen
            return "%d event(s) in %d page(s); %d page(s) naming another checkpoint" % (len(seen), len(pages), len(other))
        self.check("GR19", "groups 8.1", "group-sync's pages: next whenever more is true, the caller's after goes on "
                   "after the last event sent, state with the first page only", pages_check)

        def foreign_after():
            want = st.get("paged") or set(st["all"])
            a = self.group_call("group-sync", {"group": gid, "have": {}, "after": "x-conformance-not-a-cursor"})
            if a.status != 200:
                raise Fail("an after the server never gave got %s: it answers as without it (groups 8.1)" % a.short())
            self.signed(a, 200)
            got = set()
            for env in a.json.get("events") or []:
                try:
                    got.add(read_envelope(env, gid)[0])
                except GroupFault as e:
                    raise Fail(str(e))
            nxt = a.json.get("next")
            if a.json.get("more") is True and isinstance(nxt, str) and nxt:
                for env in self.sync_events(gid, {"group": gid, "have": {}, "after": nxt}):
                    try:
                        got.add(read_envelope(env, gid)[0])
                    except GroupFault:
                        pass
            missing = [e for e in want if e not in got]
            if missing:
                raise Fail("with an after the server never gave, %d event(s) missing: it answers as without it" % len(missing))
            return "answered as without it: %d event(s)" % len(got)
        self.check("GR20", "groups 8.1", "group-sync with an after the server never gave: answered as without it",
                   foreign_after)

        now = int(time.time())
        seq = [0]

        def mine(typ, **extra):
            seq[0] += 1
            p = {"group": gid, "type": typ, "signer": me, "member": me, "seq": seq[0], "date": now}
            p.update(extra)
            return p

        def push(*envs, kept=True):
            # Only what is meant to be kept is served on the server's
            # group-sync: a probe meant to be refused, served later, could be
            # kept then (the one dated ahead, once its date is near) and,
            # with its seq taken since, make an equivocation.
            if kept:
                self.peer.group_events.extend(envs)
            a = self.group_call("group-push", {"group": gid, "events": list(envs)})
            self.signed(a, 200)
            if a.json != {}:
                raise Fail("group-push's 200 isn't {} (groups 8.2): %r" % a.body[:80])
            return a

        def kept_seq():
            h, _ = self.server_have(gid)
            return h.get(me, 0)

        def profile():
            env, _ = self.sign_event(mine("profile", name="MSFP conformance suite", encryptionKey=b64u(os.urandom(32)),
                                          nextCommitment=self.next_keys[0].commitment))
            push(env)
            n = kept_seq()
            if n != 1:
                raise Fail("the server's have names %r for the suite after its profile (seq 1) was pushed" % n)
            return "kept: have %s = 1" % me[:8]
        if not self.check("GR11", "groups 3.2, 8.2", "the suite's profile, pushed: a signed 200 {}, and kept", profile):
            return

        def unknown_type():
            env, _ = self.sign_event(mine("x-conformance", note="an unknown type"))
            push(env)
            n = kept_seq()
            if n != 2:
                raise Fail("an unknown type well signed wasn't kept: have %r, expected 2 (groups 3.3: kept and passed on)" % n)
            return "kept"
        self.check("GR12", "groups 3.3", "an event of an unknown type, well signed: kept", unknown_type)

        def refused(label, payload, env=None):
            if env is None:
                env, _ = self.sign_event(payload)
            before = kept_seq()
            push(env, kept=False)
            after = kept_seq()
            seq[0] = before   # the next probe reuses the seq
            if after != before:
                raise Fail("%s was kept: have went from %d to %d" % (label, before, after))
            return "not kept"

        def forged():
            env, _ = self.sign_event(mine("x-conformance"))
            sig = bytearray(unb64u(env["signature"]))
            sig[0] ^= 1
            return refused("a forged signature", None, {"event": env["event"], "signature": b64u(bytes(sig))})
        self.check("GR13", "groups 3.2", "an event whose signature doesn't verify: not kept", forged)

        def future():
            return refused("an event dated 10 minutes ahead", mine("x-conformance", date=now + 600))
        self.check("GR14", "groups 3.2", "an event dated 10 minutes in the future: not kept", future)

        def other_group():
            return refused("an event of another group", mine("x-conformance", group=b64u(os.urandom(32))))
        self.check("GR15", "groups 3.2", "an event of another group, in this group's push: not kept", other_group)

        def too_big():
            return refused("a payload over 4,096 bytes", mine("x-conformance", note="x" * 4200))
        self.check("GR16", "groups 3.1", "an event whose payload is over 4,096 bytes: not kept", too_big)

        def proof_unknown():
            a = self.group_call("group-proof", {"group": gid, "checkpoint": b64u(os.urandom(32))})
            self.signed(a, 404, "not-found")
            return "the signed 404 not-found"
        self.check("GR22", "groups 8.5", "group-proof about a checkpoint the server holds no proof of: the signed 404 "
                   "not-found", proof_unknown)

        def member_proof():
            """A member's checkpoint proves nothing against the owner (groups
            3.7): the suite signs one over a made-up document, with its own
            kept events as covered, and names it in a group-push; the server
            fetches it with group-proof, and neither keeps it nor names it."""
            if not self.inbound:
                raise Skip("the suite says it can't be called: the server can't fetch the proof from it")
            server = next((p["member"] for p in st["all"].values() if p["type"] == "founded"), None)
            owner_seq = max([p.get("ownerSeq", 0) for p in st["all"].values() if is_int(p.get("ownerSeq"))] + [1])
            top = kept_seq()
            covered = []
            for env in self.peer.group_events:
                try:
                    eid, p, _ = read_envelope(env, gid)
                except GroupFault:
                    continue
                if p["member"] == me and 1 <= p["seq"] <= top:
                    covered.append(((p["seq"], eid), env))
            covered.sort(key=lambda x: x[0])
            if not covered:
                raise Skip("the server keeps none of the suite's events to cover")
            doc = dumps({"group": gid, "ownerSeq": owner_seq + 1, "owner": server, "name": "x-conformance, a made-up document",
                         "settings": {"waitDays": 3, "capPerDay": 5}, "members": [], "bans": [], "out": []})
            # A seq far above the line: never kept as an event, whatever happens to the proof.
            cp, cid = self.sign_event({"group": gid, "type": "checkpoint", "signer": me, "member": me, "seq": 10 ** 6,
                                       "date": now, "ownerSeq": owner_seq + 1, "watermarks": {me: top},
                                       "state": b64u(hashlib.sha256(doc).digest()),
                                       "covered": covered_hash([i for (_, i), _ in covered])})
            with self.peer.lock:
                self.peer.group_proofs[cid] = {"checkpoints": [cp], "state": b64u(doc),
                                               "events": [e for _, e in covered], "more": False}
            t0 = time.time()
            a = self.group_call("group-push", {"group": gid, "proofs": [cid]})
            self.signed(a, 200)
            if a.json != {}:
                raise Fail("group-push's 200 isn't {} (groups 8.2): %r" % a.body[:80])
            fetched = []
            while time.time() < t0 + 30 and not fetched:
                time.sleep(1)
                fetched = [r for r in self.peer.since(t0, call="group-proof") if r.get("key") in self.server_keys]
            if not fetched:
                raise Fail("the server didn't call group-proof on the suite within 30 s of a group-push naming a checkpoint "
                           "in proofs (groups 6, 8.5: a member that lacks it fetches it from the member that named it)")
            asked = [r["json"].get("checkpoint") for r in fetched if isinstance(r.get("json"), dict)]
            if cid not in asked:
                raise Fail("the server's group-proof asked for %r, not the checkpoint named, %s" % (asked, cid))
            time.sleep(2)
            a = self.group_call("group-sync", {"group": gid, "have": {}})
            self.signed(a, 200)
            named = a.json.get("proofs")
            if isinstance(named, list) and cid in named:
                raise Fail("the server keeps the proof and names it in group-sync's proofs: a checkpoint signed by a "
                           "member, not the owner, proves nothing (groups 3.7)")
            return "fetched with group-proof (%d call(s)); not kept, not named in group-sync's proofs" % len(fetched)
        self.check("GR23", "groups 3.7, 6, 8.5", "a proof about a member's checkpoint, named in group-push: fetched with "
                   "group-proof, then neither kept nor named", member_proof)

        self.mail_checks(gid, st, seq, mine, push, kept_seq)

        def sync_caller():
            """The server as group-sync's caller: the suite signs 3 notes it
            doesn't push, and serves them one per page (peer.SYNC_PAGE); the
            server's own group-sync, every 10 minutes or so, takes them."""
            if not self.inbound:
                raise Skip("the suite says it can't be called: no group-sync reaches it")
            seq[0] = kept_seq()
            notes = [self.sign_event(mine("x-conformance", note="for the server's group-sync, %d of 3" % (i + 1)))[0]
                     for i in range(3)]
            last = seq[0]
            t0 = time.time()
            with self.peer.lock:
                self.peer.group_events.extend(notes)
            kept = False
            try:
                while time.time() < t0 + SYNC_WAIT:
                    if kept_seq() >= last:
                        kept = True
                        break
                    time.sleep(5)
            finally:
                if not kept:
                    # Never served again: the suite's next event takes these seqs.
                    with self.peer.lock:
                        self.peer.group_events[:] = [e for e in self.peer.group_events if e not in notes]
            calls = [r for r in self.peer.since(t0, call="group-sync")
                     if r.get("key") in self.server_keys and isinstance(r.get("json"), dict)]
            if not calls:
                raise Skip("no group-sync of the server's reached the suite in %d s (groups 6: every 10 minutes, with one "
                           "member chosen at random)" % SYNC_WAIT)
            first, chains = None, 0
            for i, r in enumerate(calls):
                j = r["json"]
                if "after" not in j:
                    first = j
                try:
                    ans = json.loads(r.get("answer") or b"")
                except ValueError:
                    continue
                if ans.get("more") is not True:
                    continue
                chains += 1
                if i + 1 == len(calls):
                    if kept:
                        break   # what this answer left came by group-push meanwhile
                    raise Fail("after an answer with more true, the server didn't call group-sync again")
                nj = calls[i + 1]["json"]
                if nj.get("after") != ans.get("next"):
                    raise Fail("after an answer with more true and next %r, the server's next group-sync has after %r "
                               "(groups 8.1: the answer's next)" % (ans.get("next"), nj.get("after")))
                if first is not None and (nj.get("have") != first.get("have") or nj.get("checkpoint") != first.get("checkpoint")):
                    raise Fail("going on, the server's group-sync has have %s and checkpoint %r, not its first call's %s "
                               "and %r (groups 8.1: the same as in the first call)"
                               % (json.dumps(nj.get("have"), sort_keys=True), nj.get("checkpoint"),
                                  json.dumps(first.get("have"), sort_keys=True), first.get("checkpoint")))
            if not kept:
                raise Fail("the server called group-sync %d time(s) but didn't keep the 3 notes it lacked" % len(calls))
            if not chains:
                raise Skip("the 3 notes were kept, but no group-sync of the server's took a page with more true "
                           "(they came another way)")
            return "%d group-sync call(s), going on with after and its first call's have and checkpoint; the 3 notes kept" \
                % len(calls)
        self.check("GR21", "groups 6, 8.1", "the server as group-sync's caller: it goes on from next with after, and the "
                   "have and checkpoint of its first call", sync_caller)

        def leave():
            seq[0] = kept_seq()
            env, _ = self.sign_event(mine("left"))
            push(env)
            deadline = time.time() + 10
            while time.time() < deadline:
                a = self.group_call("group-sync", {"group": gid, "have": {}})
                if a.status == 404 and (not a.signed or a.problem_type() == "not-found"):
                    return "left; group-sync then gets the %s 404" % ("signed" if a.signed else "plain")
                time.sleep(1)
            raise Fail("after the suite's left, group-sync still gets %s: a member that left isn't heard (groups 3.5, 8)"
                       % a.short())
        self.check("GR17", "groups 3.5, 7, 8", "the suite leaves: kept, and group-sync is then refused with a 404", leave)

    # ---- the mail (groups 4, 5, 8.3): a second identity of the suite's asks to pair ----------

    def mail_checks(self, gid, st, seq, mine, push, kept_seq):
        """Named admin by the server's operator, the suite signs joined for a
        second identity of its own, N, that can't be called; N signs its
        profile and sends the server a sealed request; the server's operator
        accepts; the server sends N a sealed answer with its address (N can't
        be called), and N calls group-pair on it."""
        from . import hpke
        from .checks import Fail, Skip
        from .wire import Client, Key, make_uncallable_address, read_pins
        me = self.key.text
        server = None
        for p in st["all"].values():
            if p["type"] == "founded":
                server = p["member"]
        profiles = [p for p in st["all"].values() if p["type"] == "profile" and p["member"] == server]
        if not profiles or unb64u(profiles[-1].get("encryptionKey") or "", 32) is None:
            self.skip("GM1", "groups 4, 5", "the mail checks", "the server's list has no profile with an encryptionKey "
                      "(groups 4 step 5: each member signs one)")
            return
        server_x = unb64u(max(profiles, key=lambda p: p["seq"])["encryptionKey"], 32)
        t0 = time.time()

        def admin_event():
            try:
                a = self.group_call("group-sync", {"group": gid, "have": {}})
            except OSError:
                return None
            if a.status != 200 or not a.signed:
                return None
            for env in self.sync_events(gid, {"group": gid, "have": {}}):
                try:
                    _, p, _ = read_envelope(env, gid)
                except GroupFault:
                    continue
                if p["type"] == "admin" and p.get("target") == me and p.get("on") is True:
                    return p
            return None
        self.ask_operator("admin", "name 'MSFP conformance suite' (fingerprint %s) an admin of the group %r"
                          % (self.key.fingerprint, st["name"]), lambda: admin_event() is not None, cid="GM1")
        n = Key()
        nx = os.urandom(32)
        n_next = Key()
        n_address = make_uncallable_address()

        def named_admin():
            p = admin_event()
            if p is None:
                raise Fail("no admin event naming the suite came within %d s" % self.a.operator_timeout)
            if not isinstance(p.get("ownerSeq"), int) or p["member"] != server:
                raise Fail("the admin event isn't an owner event (the owner's, with ownerSeq): %r" % p)
            a = self.group_call("group-sync", {"group": gid, "have": {}})
            self.signed(a, 200)
            owner_seqs = []
            for env in self.sync_events(gid, {"group": gid, "have": {}}):
                try:
                    _, x, _ = read_envelope(env, gid)
                except GroupFault:
                    continue        # not kept, as a member wouldn't
                if isinstance(x.get("ownerSeq"), int) and x["member"] == server:
                    owner_seqs.append(x["ownerSeq"])
            st["asOf"] = max(owner_seqs)
            # The suite signs joined for N, N its profile (groups 2, 4 step 5).
            seq[0] = kept_seq()
            j_env, _ = self.sign_event(mine("joined", newMember=n.text, name="MSFP conformance suite, second", asOf=st["asOf"]))
            pr = {"group": gid, "type": "profile", "signer": n.text, "member": n.text, "seq": 1, "date": int(time.time()),
                  "name": "MSFP conformance suite, second", "encryptionKey": b64u(hpke.x25519_public(nx)),
                  "nextCommitment": n_next.commitment}
            p_env, _ = self.sign_event(pr, key=n)
            push(j_env, p_env)
            h, _ = self.server_have(gid)
            if h.get(n.text) != 1:
                raise Fail("after the suite's joined for a second identity and that one's profile, have names %r for it"
                           % h.get(n.text))
            return "admin as of ownerSeq %d; joined for N and N's profile kept" % st["asOf"]
        if not self.check("GM1", "groups 2, 3.3, 3.5", "named admin by the operator, the suite's joined for a second "
                          "identity N, and N's profile: kept", named_admin, operator=True):
            return

        # N's request, sealed to the server's encryptionKey (groups 5).
        rid = os.urandom(16)
        body = {"address": n_address, "nextCommitment": n_next.commitment, "inbound": False}
        info = b"msfp-group-mail-1" + unb64u(gid, 32) + rid
        aad = n.pub + unb64u(server, 32)
        payload = {"group": gid, "id": b64u(rid), "kind": "request", "from": n.text, "to": server,
                   "expires": int(time.time()) + 86400,
                   "sealed": b64u(hpke.seal(server_x, info, aad, dumps(body)))}
        raw = dumps(payload)
        req = {"mail": b64u(raw), "signature": b64u(n.sign(MAIL_LABEL + raw))}

        def request():
            a = self.group_call("group-push", {"group": gid, "events": [], "mail": [req]})
            self.signed(a, 200)
            s2 = self.group_call("group-sync", {"group": gid, "have": {}, "mail": []})
            self.signed(s2, 200)
            ids = []
            for m in s2.json.get("mail") or []:
                try:
                    ids.append(json.loads(unb64u(m["mail"]))["id"])
                except (TypeError, ValueError, KeyError):
                    pass
            if b64u(rid) not in ids:
                raise Fail("the request isn't among the mails group-sync lists: not kept (groups 5: kept and passed on "
                           "until it expires)")
            return "kept: listed by group-sync"
        if not self.check("GM2", "groups 5, 8.1, 8.2", "N's request, sealed to the server's encryptionKey and pushed "
                          "through the suite: kept", request):
            return

        def not_kept(label, mp, signer, flip=False):
            raw3 = dumps(mp)
            sig = bytearray(signer.sign(MAIL_LABEL + raw3))
            if flip:
                sig[0] ^= 1
            env = {"mail": b64u(raw3), "signature": b64u(bytes(sig))}
            self.signed(self.group_call("group-push", {"group": gid, "events": [], "mail": [env]}), 200)
            s3 = self.group_call("group-sync", {"group": gid, "have": {}, "mail": []})
            self.signed(s3, 200)
            for m in s3.json.get("mail") or []:
                try:
                    if json.loads(unb64u(m["mail"]))["id"] == mp["id"]:
                        raise Fail("%s was kept: group-sync lists it" % label)
                except (TypeError, ValueError, KeyError):
                    pass
            return "not kept"

        def other(**over):
            mp = dict(payload, id=b64u(os.urandom(16)))
            mp.update(over)
            return mp

        self.check("GM3", "groups 5", "a mail whose signature doesn't verify: not kept",
                   lambda: not_kept("a mail with a forged signature", other(), n, flip=True))
        self.check("GM4", "groups 5", "a mail already expired: not kept",
                   lambda: not_kept("an expired mail", other(expires=int(time.time()) - 60), n))

        def answer():
            out = []
            for r in self.peer.since(t0, call="group-push"):
                for m in ((r.get("json") or {}).get("mail") or []) if isinstance(r.get("json"), dict) else []:
                    out.append(m)
            try:
                a = self.group_call("group-sync", {"group": gid, "have": {}, "mail": []})
            except OSError:
                a = None
            if a is not None and a.status == 200 and a.signed:
                out += a.json.get("mail") or []
            for m in out:
                try:
                    p = json.loads(unb64u(m["mail"]))
                except (TypeError, ValueError, KeyError):
                    continue
                if p.get("kind") == "answer" and p.get("to") == n.text and p.get("answers") == b64u(rid):
                    return m, p
            return None
        self.ask_operator("request-accept", "accept the request of 'MSFP conformance suite, second' in the group %r"
                          % st["name"], lambda: answer() is not None, cid="GM5")

        def answered():
            got = answer()
            if got is None:
                raise Fail("no answer to N's request came within %d s (groups 4.2: N can't be called, so the server "
                           "answers with its address)" % self.a.operator_timeout)
            m, p = got
            raw2 = unb64u(m["mail"])
            sig = unb64u(m.get("signature") or "", 64)
            if sig is None or not ed25519.verify_strict(self.server_keys[0], MAIL_LABEL + raw2, sig):
                raise Fail("the answer's signature doesn't verify under the server's key (groups 5)")
            if p.get("from") != server or p.get("group") != gid or not isinstance(p.get("expires"), int):
                raise Fail("the answer's from, group or expires is wrong: %r" % p)
            try:
                opened = hpke.open_(nx, b"msfp-group-mail-1" + unb64u(gid, 32) + unb64u(p["id"], 16),
                                    unb64u(server, 32) + n.pub, unb64u(p["sealed"]))
                inside = json.loads(opened)
            except (ValueError, TypeError, KeyError) as e:
                raise Fail("the answer doesn't open with N's key (HPKE base, X25519, HKDF-SHA256, AES-128-GCM; info "
                           "and aad of groups 5): %s" % e)
            if not isinstance(inside.get("address"), str) or unb64u(inside.get("nextCommitment") or "", 32) is None:
                raise Fail("the sealed answer lacks address or nextCommitment: %r" % inside)
            st["answer"] = (p, inside)
            if "name" in inside:
                raise Fail("the sealed answer carries name %r (groups 5, proposal 17: the mail carries no name; a "
                           "member's is its profile's)" % (inside["name"],))
            return "opened: address %s, %d pin(s)" % (inside["address"], len(inside.get("certificates") or []))
        if not self.check("GM5", "groups 4.2, 5", "accepted, the server answers N with a mail signed by it, sealed to "
                          "N's encryptionKey, carrying its address and no name", answered, operator=True) \
                and "answer" not in st:
            return

        def group_pair():
            p, inside = st["answer"]
            c = Client(n, inside["address"], server_keys=self.server_keys[:1], connect=self.a.connect)
            c.pins = read_pins(inside.get("certificates"))
            st["n_client"] = c
            body = {"group": gid, "answers": p["id"], "address": n_address, "nextCommitment": n_next.commitment,
                    "inbound": False}
            st["gp_body"] = body
            a = c.call("group-pair", body)
            self.signed(a, 200)
            if unb64u(a.json.get("nextCommitment") or "", 32) is None:
                raise Fail("the 200 lacks nextCommitment (groups 8.3): %r" % a.body[:120])
            if "name" in a.json:
                raise Fail("the 200 carries name %r (groups 8.3, proposal 17: neither side sends a name; a member's "
                           "is its profile's)" % (a.json["name"],))
            return "paired, nextCommitment and no name"
        if not self.check("GM6", "groups 8.3", "N calls group-pair with the answer: a signed 200 with nextCommitment "
                          "and no name; N and the server paired", group_pair):
            return

        def used():
            a = st["n_client"].call("group-pair", st["gp_body"])
            if a.status != 409 or not a.signed:
                raise Fail("got %s; expected a signed 409 (the answer was used)" % a.short())
            return "signed 409"
        self.check("GM7", "groups 8.3", "group-pair with the same answer again: a signed 409", used)

        def n_hello():
            a = st["n_client"].call("hello", {"state": "paired", "core": [0], "parts": self.suite_parts(),
                                              "address": n_address, "inbound": False,
                                              "knownKey": b64u(self.server_keys[0])})
            self.signed(a, 200)
            if a.json.get("state") != "paired":
                raise Fail("the server answers N's hello with state %r, not paired" % a.json.get("state"))
            e = st["n_client"].call("hello", {"state": "ended"})
            self.signed(e, 200)
            return "paired; then ended by N"
        self.check("GM8", "groups 4.2; core 9.2, 7.4", "N's hello: the server answers paired; N then ends the pairing",
                   n_hello)
