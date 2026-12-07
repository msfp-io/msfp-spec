package main

// Proposal 20 in the groups part (spec/v0/groups.md sections 3.2 and 3.7):
// overflow proofs, a checkpoint with its state document, the retirement
// lines, the selected checkpoint and the proofs against the owner. The
// rules are written here from the specification alone, and read back from
// the file by verify.go.

import (
	"cmp"
	"encoding/json"
	"fmt"
	"slices"
	"sort"
	"strings"
	"time"
)

// ---- overflow (section 3.2) ---------------------------------------------------

type gOverflow struct {
	Name     string   `json:"name"`
	Member   string   `json:"member"`
	Events   []gEvent `json:"events"`
	Overflow bool     `json:"overflow"`
	Day      string   `json:"day,omitempty"`
}

// overflowDay is the earliest UTC day a member's events prove overflow on:
// more than 100 events of that day, or more than 10 profiles, each signed
// with the member's key (these vectors don't rotate keys: its member ID),
// checkpoint and left left out. "" when they prove none.
func overflowDay(member, group string, events []gEvent) string {
	all, profiles := map[string]int{}, map[string]int{}
	seen := map[string]bool{}
	for _, e := range events {
		k, err := check(e, group, 1<<62)
		if err != nil || k.member != member || k.signer != member || seen[e.ID] {
			continue
		}
		seen[e.ID] = true
		if k.typ == "checkpoint" || k.typ == "left" {
			continue
		}
		day := time.Unix(k.date, 0).UTC().Format("2006-01-02")
		all[day]++
		if k.typ == "profile" {
			profiles[day]++
		}
	}
	var days []string
	for d, n := range all {
		if n > 100 || profiles[d] > 10 {
			days = append(days, d)
		}
	}
	if len(days) == 0 {
		return ""
	}
	sort.Strings(days)
	return days[0]
}

func overflowCases(g string) []gOverflow {
	c := keyGC.text()
	day := int64(groupDate + 86400) // the day after the examples' list
	ev := func(k key, sq int64, date int64, typ string) gEvent {
		p := map[string]any{"group": g, "type": typ, "signer": k.text(), "member": c, "seq": sq, "date": date}
		if typ == "profile" {
			p["name"] = fmt.Sprintf("C %d", sq)
		}
		return signEvent(fmt.Sprintf("C's seq %d", sq), k, p)
	}
	run := func(n int, typ string, lastNextDay, lastForged bool) []gEvent {
		var l []gEvent
		for i := range n {
			sq := int64(2 + i)
			k, date := keyGC, day+int64(i)
			if i == n-1 && lastNextDay {
				date = day + 86400
			}
			if i == n-1 && lastForged {
				k = keyGN
			}
			l = append(l, ev(k, sq, date, typ))
		}
		return l
	}
	cases := []gOverflow{
		{Name: "101 events of C dated one UTC day: overflow, C out from that day", Events: run(101, "x-vector", false, false)},
		{Name: "100 events of C that day and one the next: no overflow", Events: run(101, "x-vector", true, false)},
		{Name: "11 profiles of C in one UTC day: overflow", Events: run(11, "profile", false, false)},
		{Name: "101 events that day, one signed by another key than C's: 100 of C's, no overflow", Events: run(101, "x-vector", false, true)},
	}
	for i := range cases {
		cases[i].Member = c
		cases[i].Day = overflowDay(c, g, cases[i].Events)
		cases[i].Overflow = cases[i].Day != ""
	}
	return cases
}

// ---- a checkpoint and its state document (section 3.7) ---------------------------

type gDocMember struct {
	ID     string `json:"id"`
	Seq    int64  `json:"seq"`
	Date   int64  `json:"date"`
	Admin  int64  `json:"admin,omitempty"`
	Joined string `json:"joined,omitempty"`
}

type gDoc struct {
	Group    string           `json:"group"`
	OwnerSeq int64            `json:"ownerSeq"`
	Owner    string           `json:"owner"`
	Heir     string           `json:"heir,omitempty"`
	Name     string           `json:"name"`
	Settings map[string]int64 `json:"settings"`
	Members  []gDocMember     `json:"members"`
	Bans     []string         `json:"bans"`
	Out      []any            `json:"out"`
}

type gCheckpoint struct {
	Name       string           `json:"name"`
	Watermarks map[string]int64 `json:"watermarks"`
	Document   string           `json:"document"`
	State      string           `json:"state"`
	CoveredIDs []string         `json:"coveredIds"`
	Covered    string           `json:"covered"`
	Event      gEvent           `json:"event"`
}

// coveredHash is section 3.7's covered: SHA-256 of the IDs, decoded and
// in the order given.
func coveredHash(ids []string) string {
	var b []byte
	for _, id := range ids {
		d, _ := b64.DecodeString(id)
		b = append(b, d...)
	}
	return b64.EncodeToString(sha(b))
}

// coveredIDs lists the replayed events of the raised members from the line
// (0 here) to their watermarks, sorted by member ID, then seq, then ID.
func coveredIDs(kept []*gKept, watermarks map[string]int64) []string {
	var l []*gKept
	for _, k := range kept {
		if w, ok := watermarks[k.member]; ok && k.seq <= w {
			l = append(l, k)
		}
	}
	slices.SortFunc(l, func(a, b *gKept) int {
		return cmp.Or(strings.Compare(a.member, b.member), cmp.Compare(a.seq, b.seq), strings.Compare(a.e.ID, b.e.ID))
	})
	var ids []string
	for _, k := range l {
		ids = append(ids, k.e.ID)
	}
	return ids
}

// checkpointOf sums up the valid events of the examples: every member at
// its last replayed seq, as the owner A's checkpoint at ownerSeq 10.
func checkpointOf(valid []gEvent, g string) gCheckpoint {
	var kept []*gKept
	for _, e := range valid {
		k, err := check(e, g, groupNow)
		if err != nil {
			panic(e.Name + ": " + err.Error())
		}
		kept = append(kept, k)
	}
	st, verdict, _ := computeGroup(slices.Clone(kept))
	watermarks := map[string]int64{}
	joinedBy := map[string]string{}
	var bans []string
	for _, k := range kept {
		if v := verdict[k.e.ID]; v != "counted" && v != "refused" {
			continue
		}
		watermarks[k.member] = max(watermarks[k.member], k.seq)
		if verdict[k.e.ID] == "counted" && k.typ == "joined" {
			joinedBy[strOf(k.p, "newMember")] = k.e.ID // the last one that counted names it
		}
	}
	for id, target := range st.bans {
		if slices.Contains(st.Banned, target) {
			bans = append(bans, id)
		}
	}
	sort.Strings(bans)
	doc := gDoc{Group: g, OwnerSeq: 10, Owner: st.Owner, Heir: st.Heir, Name: st.Name,
		Settings: map[string]int64{"waitDays": st.Settings["waitDays"], "capPerDay": st.Settings["capPerDay"]}, Bans: bans, Out: []any{}}
	if doc.Bans == nil {
		doc.Bans = []string{}
	}
	for _, m := range sorted(st.Members) {
		dm := gDocMember{ID: m, Seq: watermarks[m], Date: st.lastDate[m], Joined: joinedBy[m]}
		for _, c := range st.adminLog {
			if c.target == m {
				if c.on {
					dm.Admin = c.ownerSeq
				} else {
					dm.Admin = 0
				}
			}
		}
		doc.Members = append(doc.Members, dm)
	}
	docBytes, err := json.Marshal(doc)
	if err != nil {
		panic(err)
	}
	ids := coveredIDs(kept, watermarks)
	a := keyA.text()
	ev := signEvent("A's checkpoint at ownerSeq 10", keyA, map[string]any{"group": g, "type": "checkpoint", "signer": a, "member": a,
		"seq": watermarks[a] + 1, "date": groupDate + 60*(watermarks[a]+1), "ownerSeq": 10, "watermarks": watermarks,
		"state": b64.EncodeToString(sha(docBytes)), "covered": coveredHash(ids)})
	return gCheckpoint{Name: "A sums up the examples' valid events: every member at its last replayed seq",
		Watermarks: watermarks, Document: string(docBytes), State: b64.EncodeToString(sha(docBytes)),
		CoveredIDs: ids, Covered: coveredHash(ids), Event: ev}
}

// ---- lines, the selected checkpoint, proofs against the owner ------------------------

type gOwnerProof struct {
	Kind string   `json:"kind"` // "equivocation" (one ownerSeq) or "regression" (a line lowered)
	IDs  []string `json:"ids"`  // the two checkpoints, sorted
}

type gLines struct {
	Name        string           `json:"name"`
	Checkpoints []gEvent         `json:"checkpoints"`
	Lines       map[string]int64 `json:"lines"`
	Selected    string           `json:"selected"`
	Proofs      []gOwnerProof    `json:"proofs"`
}

type gCP struct {
	id         string
	ownerSeq   int64
	watermarks map[string]int64
}

// readCheckpoints keeps the checkpoints signed by the owner at their
// ownerSeq (A at every ownerSeq of these vectors: no owner event moves it).
func readCheckpoints(events []gEvent, g, owner string) []gCP {
	var l []gCP
	for _, e := range events {
		k, err := check(e, g, 1<<62)
		if err != nil || k.typ != "checkpoint" || k.signer != owner || k.member != owner {
			continue
		}
		o, ok := num64(k.p, "ownerSeq")
		wm, _ := k.p["watermarks"].(map[string]any)
		if !ok || wm == nil {
			continue
		}
		cp := gCP{id: e.ID, ownerSeq: o, watermarks: map[string]int64{}}
		for m := range wm {
			if v, ok := num64(wm, m); ok && v >= 1 {
				cp.watermarks[m] = v
			}
		}
		l = append(l, cp)
	}
	return l
}

// linesOf is each member's line: the highest seq any checkpoint gives it.
func linesOf(cps []gCP) map[string]int64 {
	lines := map[string]int64{}
	for _, c := range cps {
		for m, v := range c.watermarks {
			lines[m] = max(lines[m], v)
		}
	}
	return lines
}

// selectedOf is the highest ownerSeq, then the lowest ID.
func selectedOf(cps []gCP) string {
	best := -1
	for i, c := range cps {
		if best < 0 || c.ownerSeq > cps[best].ownerSeq || (c.ownerSeq == cps[best].ownerSeq && c.id < cps[best].id) {
			best = i
		}
	}
	if best < 0 {
		return ""
	}
	return cps[best].id
}

// ownerProofs are the pairs that prove the owner misbehaved: two at one
// ownerSeq, or a member lower in the one of higher ownerSeq (a member a
// checkpoint leaves out is never lower).
func ownerProofs(cps []gCP) []gOwnerProof {
	var out []gOwnerProof
	for i := range cps {
		for j := i + 1; j < len(cps); j++ {
			a, b := cps[i], cps[j]
			pair := sorted([]string{a.id, b.id})
			if a.ownerSeq == b.ownerSeq {
				out = append(out, gOwnerProof{"equivocation", pair})
				continue
			}
			lo, hi := a, b
			if lo.ownerSeq > hi.ownerSeq {
				lo, hi = hi, lo
			}
			for m, v := range hi.watermarks {
				if w, ok := lo.watermarks[m]; ok && v < w {
					out = append(out, gOwnerProof{"regression", pair})
					break
				}
			}
		}
	}
	slices.SortFunc(out, func(x, y gOwnerProof) int {
		return cmp.Or(strings.Compare(x.Kind, y.Kind), strings.Compare(x.IDs[0], y.IDs[0]), strings.Compare(x.IDs[1], y.IDs[1]))
	})
	if out == nil {
		out = []gOwnerProof{}
	}
	return out
}

func linesCases(g string, first gCheckpoint) []gLines {
	a, b, c := keyA.text(), keyB.text(), keyGC.text()
	aSeq := first.Watermarks[a] + 1 // the first checkpoint's own seq
	doc := b64.EncodeToString(sha([]byte("a state document these cases don't replay")))
	// Each starts from the first one: its from names it.
	cp := func(name string, sq, ownerSeq int64, wm map[string]int64) gEvent {
		return signEvent(name, keyA, map[string]any{"group": g, "type": "checkpoint", "signer": a, "member": a,
			"seq": sq, "date": groupDate + 60*sq, "ownerSeq": ownerSeq, "watermarks": wm, "state": doc,
			"covered": b64.EncodeToString(sha([]byte(name))), "from": first.Event.ID})
	}
	cp10 := first.Event
	cp11 := cp("A raises B to 6 at ownerSeq 11, leaving the others out", aSeq+1, 11, map[string]int64{b: 6})
	cp11x := cp("A raises C to 3, also at ownerSeq 11", aSeq+2, 11, map[string]int64{c: 3})
	cp12 := cp("A gives B 3 at ownerSeq 12, below its 5 at ownerSeq 10", aSeq+3, 12, map[string]int64{b: 3})
	cases := []gLines{
		{Name: "one checkpoint: its watermarks are the lines", Checkpoints: []gEvent{cp10}},
		{Name: "a later checkpoint that raises one member: the others keep their lines, never lower for being left out",
			Checkpoints: []gEvent{cp10, cp11}},
		{Name: "two checkpoints at one ownerSeq: the lower ID selected, both raise the lines, a proof against the owner",
			Checkpoints: []gEvent{cp10, cp11, cp11x}},
		{Name: "a member lower in a later checkpoint: a proof against the owner; the line stays, the later one is still selected",
			Checkpoints: []gEvent{cp10, cp12}},
	}
	for i := range cases {
		cps := readCheckpoints(cases[i].Checkpoints, g, a)
		cases[i].Lines, cases[i].Selected, cases[i].Proofs = linesOf(cps), selectedOf(cps), ownerProofs(cps)
	}
	return cases
}

// ---- a wrong document (section 3.7) ------------------------------------------------

type gWrong struct {
	Name        string   `json:"name"`
	Checkpoints []gEvent `json:"checkpoints"` // the checkpoint, then the one its from names (none here)
	Document    string   `json:"document"`
	Events      []gEvent `json:"events"` // those its covered names, in its order
	Wrong       bool     `json:"wrong"`
}

// wrongCases replays the first checkpoint's covered events from founded:
// its own document is theirs; the same checkpoint signed over another
// document (another name) is a wrong document.
func wrongCases(valid []gEvent, first gCheckpoint) []gWrong {
	byID := map[string]gEvent{}
	for _, e := range valid {
		byID[e.ID] = e
	}
	var covered []gEvent
	for _, id := range first.CoveredIDs {
		covered = append(covered, byID[id])
	}
	other := []byte(strings.Replace(first.Document, `"name":"Family"`, `"name":"Family, renamed by the owner alone"`, 1))
	if string(other) == first.Document {
		panic("the document's name isn't Family")
	}
	var p map[string]any
	if err := json.Unmarshal([]byte(first.Event.Payload), &p); err != nil {
		panic(err)
	}
	p["state"] = b64.EncodeToString(sha(other))
	bad := signEvent("A's checkpoint at ownerSeq 10, over another document", keyA, p)
	return []gWrong{
		{Name: "the checkpoint's own document: the replay gives it", Checkpoints: []gEvent{first.Event},
			Document: first.Document, Events: covered},
		{Name: "the same events and watermarks, the document renamed: a wrong document", Checkpoints: []gEvent{bad},
			Document: string(other), Events: covered, Wrong: true},
	}
}

// ---- in the file --------------------------------------------------------------------

type gCheckpoints struct {
	Overflow   []gOverflow `json:"overflow"`
	Checkpoint gCheckpoint `json:"checkpoint"`
	Lines      []gLines    `json:"lines"`
	Wrong      []gWrong    `json:"wrongDocument"`
}

func checkpointVectors(events []gEvent, g string) gCheckpoints {
	var valid []gEvent
	for _, e := range events {
		if e.Valid {
			valid = append(valid, e)
		}
	}
	first := checkpointOf(valid, g)
	return gCheckpoints{Overflow: overflowCases(g), Checkpoint: first, Lines: linesCases(g, first), Wrong: wrongCases(valid, first)}
}
