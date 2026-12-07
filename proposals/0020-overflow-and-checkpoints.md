# Proposal 20: Overflow as a proof, and checkpoints

Status: Adopted 2026-12-06, written into spec/v0 (groups.md). The same
day, `group-sync` gained a cursor (`next` and `after`, decision 13):
without it, a copy that took a new checkpoint from an answer's first
page never got the rest of the retired events. Then a wrong-document
proof became one any copy can check (decisions 14 to 17): a checkpoint
names the one it started from (`from`), its document counts proofs
among its own events only, and the proof travels whole with the new
`group-proof` call. On 2026-12-07, a checkpoint that raises a member
past a ban raises its target up to the ban's `lastSeq` (decision 18), so
that a recent ban of the owner's no longer holds checkpoints up.

Builds on [proposal 12](0012-groups.md) (groups). Comes from an external
review of version 0 (a language model's, 2026-12-06), whose findings were
checked one by one against the specification; two held, G-01 and G-02
below, and the design here was worked out with the reviewer over several
rounds.

Touches: [groups](../spec/v0/groups.md) sections 1, 3.2, 3.3, 3.5, 3.6,
the new 3.7, 7, 8.1, 11 and 12. The core and the other parts are
untouched.

## Problem

**G-01: copies can disagree for good.** Groups section 3.2 capped what a
copy keeps (100 events of a member a day, 10,000 in all, 100,000 for the
group) and counted "the events already kept first". A member that signs
more than its 100 events of a day has them kept by each copy in the order
they arrived, so copies keep different events; a day's count never frees
room, so they never converge. The section said so ("copies may differ in
the events of one that does") but not that the state follows: an admin
over its cap can leave honest copies disagreeing about bans and joins.

**G-02: a group's life is finite.** Nothing ever removed an event. Past
100,000 events the group kept nothing more, the owner's ban included;
a member past 10,000 could sign nothing more. Open question 1 asked about
"a snapshot to start from, signed by the owner?", for large groups only.

A snapshot alone can't keep today's rules: a proof of equivocation can
arrive at any time (dates have no lower bound), and cuts everything its
member did after it, the members it invited included. No prefix of the
list is ever final, so no summary of it can replace it without changing
what a late proof does.

## Proposal

1. **Overflow is a proof**, like equivocation. More than 100 events of a
   member dated in one UTC day (or 10 `profile`s), each under its key in
   force, prove misbehaviour; a copy keeps them as the proof and passes
   it on whole. From that day on, none of the member's events counts,
   and it is out as if banned; with several days, the earliest. The
   outcome no longer depends on what arrived first.
2. **The lifetime cap per member counts from its retirement line**, by
   `seq`, so every copy refuses the same events and a checkpoint makes
   room again. The group's cap leaves out owner events, so the owner can
   always ban and checkpoint.
3. **Checkpoints.** The owner signs `checkpoint`: per member it raises, a
   watermark (`seq`); the SHA-256 of a self-contained state document; the
   SHA-256 of the IDs of the events it covers.
   - **The retirement line** of a member is the highest watermark any
     kept checkpoint gives it. Events at or below it are retired: final,
     never counted again. The line only rises, so a copy never needs what
     it dropped, and arrival order doesn't change it.
   - **The selected checkpoint**, the highest `ownerSeq` then the lowest
     ID, is where the replay starts. Its document stands alone, so a
     later or better checkpoint never needs the one before.
   - **Late proofs** change nothing retired; the member is out from its
     first event above the line.
   - **What a copy keeps**: the events above the line; the selected
     checkpoint and, per member, one that gives its line; `founded`, the
     `owner` events, each member's `joined`, latest `profile`, `rotated`
     and `revoked`, the bans in force; the events of the line's day (the
     day caps and `capPerDay` count them); the proofs.
   - Checkpoints count toward no cap, and need no owner event before
     them.
4. **Proofs against the owner**: two checkpoints at one `ownerSeq`; a
   member's watermark lower in a later checkpoint; a document that the
   covered events don't give. Any of them freezes the owner as a vanished
   one, except its checkpoints, which keep working: copies may have
   dropped history on them.
5. **Leaving**: a member's `left` (the lowest pending one) counts toward
   no cap and waits for its `joined` without the 30-day limit.
6. **Moving to a new group**, when the owner is gone or frozen: members
   join the new group first, so their links gain it as a relation, then
   leave the old one. Nothing carries over by itself.

## Alternatives considered

- **Keeping the 100 events of a day with the lowest IDs** instead of the
  first arrived: copies would converge, but a member could sign more
  events to push earlier ones out, changing the state after the fact.
- **An authoritative owner snapshot** of the state, without a line: it
  gives the owner the power to assert any state, and a late conflicting
  snapshot would need history the copies dropped.
- **A grace period before dropping** what a checkpoint covers: with the
  line only rising and documents standing alone, nothing needs it; it
  would only add a dependence on clocks.
- **A daily cap on checkpoints, or a rule that each must raise a line**:
  the first would bring G-01 back for checkpoints, the second depends on
  which checkpoints a copy has seen. A copy keeps at most the selected
  checkpoint and one per member, so flooding costs signature checks, not
  storage.
- **Freezing a misbehaving owner's checkpoints too**: a copy may already
  have dropped history on them; refusing them later would need it back.
- **Collective finality** (a quorum of members): it adds availability
  requirements, and still can't prove that no older conflict exists.
- **Keeping the whole list for ever**: the original problem.

## Cost

- **Specification**: groups.md, above.
- **Vectors and conformance**: [vectors/v0/groups.json](../vectors/v0/groups.json)
  has `overflow`, `checkpoint` (a state document, `state` and `covered`)
  and `lines` (lines, the selected checkpoint, proofs against the owner),
  checked by tools/vectors and read again by the conformance suite's own
  readers. Against a server, the suite checks `group-sync` naming a
  checkpoint the server doesn't select (GR18). It doesn't push an
  overflow at a server: the suite would be out of the group, and its
  later group checks with it.
- **Overfin** (msfp-go) and **the plugin** (msfp-dotnet): both keep
  groups' events; each needs the overflow proof, the checkpoint event and
  its document, the line, the selection, what a copy keeps, and the new
  `group-sync` members.

## Compatibility

Version 0 is a draft. A copy that doesn't know `checkpoint` keeps it as
an unknown type (section 3.3) and passes it on, but keeps replaying the
whole list: it disagrees with the others once they drop events. Members
should all move to this version before the owner signs a checkpoint.

[Proposal 18](0018-owner-succession.md) (to be reviewed) would replace
the vanished owner's freeze with a claim by a successor. With it, a group
whose owner vanished could checkpoint again under the new owner; a frozen
owner (point 4) would need its own answer there.

## Open points

- The numbers: 30 days left out of a checkpoint, 50,000 events above the
  line before one, 512 KiB for a document, about 60 members raised by
  one checkpoint (an event's 4,096 bytes).
- An admin event whose `asOf` is at or below the selected checkpoint is
  judged as of that checkpoint, a small change from before: an admin
  removed before the checkpoint, whose events above its line but within
  the removal's `lastSeq` would have counted, no longer has them count.
  The owner can avoid it by raising that member's line past the
  removal's `lastSeq`.
- The group's cap (100,000 events above the line) still keeps what
  arrived first, as the not-ready caps do. Room comes back with the next
  checkpoint, so copies converge again; in a group whose owner is gone
  or frozen it never comes back, and copies of a full group may differ
  for good. Moving to a new group is the answer this proposal gives.
- Nothing here has been formally modelled; the reviewer recommended
  checking convergence by delivering the same events in different orders
  to several implementations.
