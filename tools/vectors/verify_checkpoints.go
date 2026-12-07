package main

import (
	"encoding/json"
	"fmt"
	"maps"
	"reflect"
	"slices"
)

// verifyCheckpoints reads groups.json's overflow, checkpoint and lines
// back from the file and checks each against the rules of groups sections
// 3.2 and 3.7.
func verifyCheckpoints(gf obj) []error {
	var errs []error
	bad := func(format string, a ...any) { errs = append(errs, fmt.Errorf("v0/groups.json: "+format, a...)) }
	g := str(gf, "group")
	envelopes := func(where string, l []any) []gEvent {
		var out []gEvent
		for _, v := range l {
			e := v.(obj)
			ge := gEvent{Name: str(e, "name"), Event: str(e, "event"), Signature: str(e, "signature"), ID: str(e, "id")}
			pb, _ := b64.DecodeString(ge.Event)
			if string(pb) != str(e, "payload") || b64.EncodeToString(sha(pb)) != ge.ID {
				bad("%s: %s: payload or id isn't the event's", where, ge.Name)
			}
			out = append(out, ge)
		}
		return out
	}

	for _, v := range gf["overflow"].([]any) {
		c := v.(obj)
		events := envelopes("overflow", c["events"].([]any))
		day := overflowDay(str(c, "member"), g, events)
		if day != str(c, "day") || (day != "") != (c["overflow"] == true) {
			bad("overflow: %s: the events give day %q", str(c, "name"), day)
		}
	}

	cp := gf["checkpoint"].(obj)
	ev := envelopes("checkpoint", []any{cp["event"]})[0]
	k, err := check(ev, g, 1<<62)
	if err != nil || k.typ != "checkpoint" || k.signer != keyA.text() {
		bad("checkpoint: the event isn't A's checkpoint: %v", err)
	} else {
		doc := []byte(str(cp, "document"))
		if checkIJSON(doc) != nil || len(doc) > 512*1024 {
			bad("checkpoint: the document isn't I-JSON of at most 512 KiB")
		}
		if state := b64.EncodeToString(sha(doc)); state != str(cp, "state") || state != strOf(k.p, "state") {
			bad("checkpoint: state isn't the document's SHA-256")
		}
		var ids []string
		for _, id := range cp["coveredIds"].([]any) {
			ids = append(ids, id.(string))
		}
		if h := coveredHash(ids); h != str(cp, "covered") || h != strOf(k.p, "covered") {
			bad("checkpoint: covered isn't the SHA-256 of coveredIds")
		}
		a, _ := json.Marshal(k.p["watermarks"])
		b, _ := json.Marshal(cp["watermarks"])
		if string(a) != string(b) {
			bad("checkpoint: watermarks differ from the event's")
		}
		var d map[string]any
		_ = json.Unmarshal(doc, &d)
		if d["group"] != g || d["ownerSeq"] != k.p["ownerSeq"] || d["owner"] != keyA.text() {
			bad("checkpoint: the document's group, ownerSeq or owner aren't the checkpoint's")
		}
		// Each member of the document at its watermark.
		wm := k.p["watermarks"].(map[string]any)
		for _, m := range d["members"].([]any) {
			mo := m.(map[string]any)
			w, ok := wm[mo["id"].(string)]
			if !ok {
				w = float64(0) // a member without an event yet: seq 0
			}
			if w != mo["seq"] {
				bad("checkpoint: member %s at seq %v in the document, %v in watermarks", mo["id"], mo["seq"], w)
			}
		}
	}

	for _, v := range gf["lines"].([]any) {
		c := v.(obj)
		name := str(c, "name")
		cps := readCheckpoints(envelopes("lines", c["checkpoints"].([]any)), g, keyA.text())
		if len(cps) != len(c["checkpoints"].([]any)) {
			bad("lines: %s: a checkpoint isn't A's", name)
		}
		want := map[string]int64{}
		for m, x := range c["lines"].(obj) {
			want[m] = int64(x.(float64))
		}
		if !maps.Equal(linesOf(cps), want) {
			bad("lines: %s: the lines aren't the highest watermarks", name)
		}
		if selectedOf(cps) != str(c, "selected") {
			bad("lines: %s: selected isn't the highest ownerSeq, then the lowest ID", name)
		}
		var proofs []gOwnerProof
		for _, p := range c["proofs"].([]any) {
			po := p.(obj)
			var ids []string
			for _, id := range po["ids"].([]any) {
				ids = append(ids, id.(string))
			}
			proofs = append(proofs, gOwnerProof{str(po, "kind"), ids})
		}
		if proofs == nil {
			proofs = []gOwnerProof{}
		}
		if got := ownerProofs(cps); !reflect.DeepEqual(got, proofs) {
			bad("lines: %s: proofs aren't the pairs the rules give", name)
		}
		// The lines only rise: in any order, the same.
		rev := slices.Clone(cps)
		slices.Reverse(rev)
		if !maps.Equal(linesOf(rev), want) || selectedOf(rev) != str(c, "selected") {
			bad("lines: %s: the result depends on the checkpoints' order", name)
		}
	}
	// A wrong document: the hashes are the checkpoint's, and wrong says
	// whether the replay of its covered events from founded gives another
	// document.
	for _, v := range gf["wrongDocument"].([]any) {
		c := v.(obj)
		name := str(c, "name")
		cps := envelopes("wrongDocument", c["checkpoints"].([]any))
		events := envelopes("wrongDocument", c["events"].([]any))
		k, err := check(cps[0], g, 1<<62)
		if err != nil || k.typ != "checkpoint" || k.signer != keyA.text() || len(cps) != 1 || k.p["from"] != nil {
			bad("wrongDocument: %s: not A's checkpoint started from founded: %v", name, err)
			continue
		}
		doc := str(c, "document")
		if b64.EncodeToString(sha([]byte(doc))) != strOf(k.p, "state") {
			bad("wrongDocument: %s: state isn't the document's SHA-256", name)
		}
		var ids []string
		for _, e := range events {
			ids = append(ids, e.ID)
		}
		if coveredHash(ids) != strOf(k.p, "covered") {
			bad("wrongDocument: %s: the events aren't those covered names", name)
		}
		if replayed := checkpointOf(events, g).Document; (replayed != doc) != (c["wrong"] == true) {
			bad("wrongDocument: %s: wrong isn't whether the replay gives another document", name)
		}
	}
	return errs
}
