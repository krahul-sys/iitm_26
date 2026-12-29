"""What to recommend for each kind of cause. The first option is the recommended one."""
from __future__ import annotations

import re

from ..config import REMEDY
from ..playbooks.base import KEYS, number, tidy
from ..timeutil import shift
from .base import Option, Remedy, handles, reverse_patch, setting_patch

MIN = REMEDY["minutes"]


@handles("config")
class RestoreSetting(Remedy):
    """A setting, network rule or schedule was changed."""

    def options(self):
        r, f = self.ref, self.fault
        file, key, old, now = r["file"], r["key"], r["old"], r["new"]
        ticket, why = self.ticket()
        sort = "network" if "network" in file or "egress" in key else next((k for k in ("rate", "schedule", "resource") if re.search(KEYS[k], key, re.I)), "other")
        still = self._still_there(file, key, now)
        reason = [self.risk(f"The change had a purpose: {ticket['id']} \"{ticket['title']}\". Undoing it brings that problem back", "high", "low",
                            f"Reopen {ticket['id']} and find a way that keeps the job healthy", why)] if ticket else []
        if r.get("undocumented"):
            reason.append(self.risk("Nobody recorded this change, so there may be a reason we do not know", "medium", "medium", "Ask the team before restoring it"))
        reload = self.rerun_minutes()
        back = Option(
            f"Set {_short(key)} back to {old}", "restore", f"Undo the change that broke {f.job}: {_short(key)} goes from {now} back to {old}. Then bring back the affected hours.",
            changes=[{"where": file, "what": f"{key}: {now} → {old}", "patch": setting_patch(file, key, now, old)}],
            impact=self.effects(f"one line in {file}, which only {f.job} uses" if file.startswith("configs/") else f"one line in {file}"),
            recovery=self.recovery(), risks=reason + self.common_risks(), validation=still + self.quota_check() + self.trial_hour() + self.checks_after(),
            rollback={"when": [f"The trial hour fails, or {f.job} still fails after 2 runs", "Any check after the fix still fails 2 hours later"],
                      "how": [f"Set {_short(key)} to {now} again (same file, one line)", "Restore the previous partitions of the reloaded hours from the table's history"], "minutes": 10},
            minutes=MIN["config"] + reload, undo="in about 10 minutes, one line", approver=self._who(file), evidence=self.cause_ids + ([why] if why else []),
            target={"kind": "config", "file": file, "key": key, "to": old})
        return [back, self._second(sort, file, key, old, now, reload, ticket), self.contain()]

    def _who(self, file):
        return "Network team" if file.startswith("network") else f"Owner of {self.fault.table} ({self.owner})"

    def _still_there(self, file, key, now):
        if not file.startswith("configs/"):
            return [self.check("before", f"Is {_short(key)} still {now}?", "yes, nobody has restored it in the meantime")]
        rows = self.tools.job_config(self.fault.job)
        value = rows[0].get(key) if rows else None
        ev = self.cite(rows, f"{_short(key)} is {value} in {file} right now", quotes=[key]) if rows else None
        return [self.check("before", f"Is {_short(key)} still {now}?", "yes, nobody has restored it in the meantime", None, str(value), str(value) == str(now), ev)]

    def _second(self, sort, file, key, old, now, reload, ticket):
        f, a, b = self.fault, number(old), number(now)
        middle = None if a is None or b is None else (int(a * 0.75) if sort == "resource" else int(a * 1.5) if sort == "rate" else None)
        after = self.trial_hour() + self.checks_after()
        undo = {"when": [f"{f.job} fails or loads only part of the data again"], "how": [f"Set {_short(key)} to {old}"], "minutes": 10}
        if middle and middle not in (int(a), int(b)):
            goal = "keeps part of the saving" if sort == "resource" else "keeps part of the speed-up"
            return Option(f"Try {_short(key)} = {middle} instead", "adjust", f"A middle value that {goal}{' behind ' + ticket['id'] if ticket else ''}. Less certain to work than going back to {old}.",
                          changes=[{"where": file, "what": f"{key}: {now} → {middle}", "patch": setting_patch(file, key, now, middle)}], impact=self.effects(f"one line in {file}"), recovery=self.recovery(),
                          risks=[self.risk(f"{middle} may still {'not be enough' if sort == 'resource' else 'be too much for the partner'}; we have no run that proves it", "medium", "medium", "Do the trial hour at peak load")] + self.common_risks(),
                          validation=after, rollback=undo, minutes=MIN["config"] + reload + 15, undo="in about 10 minutes, one line", approver=self._who(file), evidence=self.cause_ids,
                          target={"kind": "config", "file": file, "key": key, "to": middle})
        if sort == "schedule":
            return Option("Catch up once and leave the schedule as it is", "adjust", f"If the pause is still wanted, start {f.job} by hand for the missed hours and decide about the schedule later.",
                          changes=[{"where": f.job, "what": "One manual run per missed hour", "patch": f"run {f.job} for {self.harm['from']} to {self.harm['to']}"}], impact=self.effects("nothing permanent; the schedule stays as it is"), recovery=self.recovery(),
                          risks=[self.risk("The table goes stale again an hour later", "high", "medium", "Set a time by which the schedule must be decided")], validation=after,
                          rollback={"when": ["The rows are wrong"], "how": ["Restore the previous partitions"], "minutes": 10}, minutes=reload, undo="in about 10 minutes",
                          approver=self._who(file), evidence=self.cause_ids, target={"kind": "rerun", "job": f.job})
        return Option("Restore it with an owner and an end date", "repair", f"Bring {_short(key)} back, and record who needs it and until when, so the next clean-up does not remove it again.",
                      changes=[{"where": file, "what": f"{key}: {now} → {old}, plus owner and review date", "patch": setting_patch(file, key, now, old) + f"\n+  \"owner\": \"{self.owner}\", \"review_by\": \"{shift(self.case.as_of, days=90)[:10]}\""}],
                      impact=self.effects(f"one line in {file}, plus an owner and a review date"), recovery=self.recovery(), risks=self.common_risks(), validation=after, rollback=undo | {"how": [f"Set {_short(key)} to {now} again"]}, minutes=MIN["config"] + reload + 20,
                      undo="in about 10 minutes", approver=self._who(file), evidence=self.cause_ids, target={"kind": "config", "file": file, "key": key, "to": old})

    def reason(self):
        return f"It undoes exactly what broke {self.fault.job}, it is one line, and {self.ref['old']} is known to work: the job ran with it until {self.fault.onset}."


@handles("credential")
class RepairCredential(Remedy):
    """A key was rotated and the new one does not work."""

    def options(self):
        r, f = self.ref, self.fault
        file, key, old, now = r["file"], r["key"], r["old"], r["new"]
        ticket, why = self.ticket()
        reload, checks = self.rerun_minutes(), self.checks_after()
        again = {"when": [f"{f.job} is still refused after 2 runs"], "how": [f"Take option B: go back to {tidy(old)} for a limited time"], "minutes": 10}
        repair = Option(
            f"Make the new credential work ({tidy(now)})", "repair", f"Keep the rotation and repair it: register {tidy(now)} for {f.job}, give it the same access as before, then bring back the affected hours.",
            changes=[{"where": now, "what": f"Register the new key version for the account of {f.job} and grant it the access the old one had", "patch": f"credential: {now}\naccount: {f.job}\naccess: same as {old}"}],
            impact=self.effects(f"the access of {tidy(now)} for {f.job}; no code and no settings"), recovery=self.recovery(),
            risks=[self.risk("The new key itself may be faulty and have to be issued again", "medium", "medium", "If one test login fails, issue a new version straight away"),
                   self.risk("Too much access is granted in a hurry", "low", "high", "Copy the access of the old key exactly; Security reviews it")] + self.common_risks(),
            validation=[self.check("before", f"Does a test login with {tidy(now)} work?", "the login succeeds and one row can be read")] + self.quota_check() + self.trial_hour() + checks,
            rollback=again, minutes=MIN["credential"] + reload, undo="in about 10 minutes, by pointing back to the old key", approver="Security team",
            evidence=self.cause_ids + ([why] if why else []), target={"kind": "config", "file": file, "key": key, "to": now})
        back = Option(
            f"Go back to the old credential for 24 hours ({tidy(old)})", "restore", f"Point {f.job} at {tidy(old)} again so data flows now, and repair the new key without time pressure.",
            changes=[{"where": file, "what": f"{key}: {tidy(now)} → {tidy(old)}", "patch": setting_patch(file, key, now, old)}], impact=self.effects(f"one line in {file}, for 24 hours"), recovery=self.recovery(),
            risks=[self.risk("The old key was retired on purpose" + (f" ({ticket['id']})" if ticket else "") + "; using it again weakens security", "high", "high", "Limit it to 24 hours and tell Security before switching", why),
                   self.risk("The old key may already be revoked", "medium", "low", "Try a test login first")] + self.common_risks(),
            validation=[self.check("before", f"Is {tidy(old)} still valid?", "a test login succeeds")] + self.trial_hour() + checks,
            rollback={"when": ["24 hours have passed, or Security objects"], "how": [f"Set {key} to {tidy(now)} again"], "minutes": 10}, minutes=MIN["config"] + reload,
            undo="in about 10 minutes, one line", approver="Security team", evidence=self.cause_ids, target={"kind": "config", "file": file, "key": key, "to": old})
        return [repair, back, self.contain()]

    def reason(self):
        return ("The key was rotated for security, so undoing the rotation would trade an outage for a risk. "
                f"If the new key cannot be repaired within an hour, use option B as a stopgap: it is about {MIN['credential'] - MIN['config']} minutes faster.")


@handles("permission")
class RestorePermission(Remedy):
    """A role was removed from the account a job uses."""

    def options(self):
        r, f = self.ref, self.fault
        file, key, old, now = r["file"], r["key"], r["old"], r["new"]
        role = key.split(":")[0]
        ticket, why = self.ticket()
        reload, checks = self.rerun_minutes(), self.checks_after()
        risk = [self.risk(f"The role was removed in {ticket['id']} \"{ticket['title']}\"; the next clean-up may remove it again", "medium", "medium", "Record in the ticket that this job needs it", why)] if ticket else []
        undo = {"when": [f"{f.job} still fails after 2 runs, or Security objects"], "how": ["Remove the role again (same line)"], "minutes": 5}
        back = Option(f"Give {f.job} its role back", "restore", f"Restore {role} for {f.job}, exactly as it was, then bring back the affected hours.",
                      changes=[{"where": file, "what": f"{key}: {now} → {old}", "patch": setting_patch(file, key, now, old)}], impact=self.effects(f"one permission of {f.job}, back to what it was"), recovery=self.recovery(), risks=risk + self.common_risks(),
                      validation=[self.check("before", "Is the role still missing?", "yes, nobody has restored it in the meantime")] + self.quota_check() + self.trial_hour() + checks,
                      rollback=undo, minutes=MIN["permission"] + reload, undo="in about 5 minutes, one line", approver="Security team", evidence=self.cause_ids + ([why] if why else []),
                      target={"kind": "config", "file": file, "key": key, "to": old})
        narrow = Option(f"Give access to {f.table} only", "repair", f"Grant write access on {f.table} instead of the whole project. Safer in the long run, but the job may need other tables too.",
                        changes=[{"where": file, "what": f"{role} for {f.job}, limited to {f.table}", "patch": f"--- a/{file}\n+++ b/{file}\n+  \"{role}:serviceAccount:{f.job}:table={f.table}\": \"{old}\""}],
                        impact=self.effects(f"one new, narrower permission for {f.job}"), recovery=self.recovery(), risks=[self.risk("The job also touches tables we do not know about and keeps failing", "medium", "medium", "Trial hour first; fall back to option A")] + self.common_risks(),
                        validation=self.trial_hour() + checks, rollback=undo, minutes=MIN["permission"] + reload + 20, undo="in about 5 minutes", approver="Security team", evidence=self.cause_ids,
                        target={"kind": "config", "file": file, "key": key, "to": f"{old} on {f.table}"})
        return [back, narrow, self.contain()]

    def reason(self):
        return f"The job worked with this role until {self.fault.onset}, so restoring it is the change we know works. Narrowing it is better done calmly afterwards."


@handles("commit")
class UndoCommit(Remedy):
    """A commit changed the logic or the libraries of a job."""

    def options(self):
        r, f = self.ref, self.fault
        sha, files, title = r["sha"], ", ".join(r["files"]), r["message"]
        log = self.tools.commits(since=self.h.trigger_ts or shift(f.onset, hours=-24))
        later = [c for c in log if c["sha"] != sha and set(c["files"]) & set(r["files"]) and c["ts"] > (self.h.trigger_ts or "")]
        ev = self.cite(log, f"{len(later)} later commits touch the same file{'s' if len(r['files']) > 1 else ''}" + (f" ({', '.join(c['sha'] for c in later)})" if later else ", so the commit can be undone cleanly"))
        risks = [self.risk(f"Later commits ({', '.join(c['sha'] for c in later)}) build on it, so undoing it may conflict", "medium", "medium", "Undo it on a branch and run the tests there first", ev)] if later else []
        risks.append(self.risk(f"Whatever \"{title}\" was meant to improve is lost again", "high", "low", "Reopen the task and bring it back with a test (option B)"))
        if len(r["files"]) > 1:
            risks.append(self.risk(f"The commit also changed {len(r['files']) - 1} other file(s), which would be undone too", "medium", "medium", "Review the full diff before merging"))
        reload, checks = self.rerun_minutes(), self.checks_after()
        test = f"a test that {'compares row counts before and after' if not self.case.anomaly(f.table, 'duplicate_rate', 'up') else 'fails on duplicate keys'}"
        undo = Option(
            f"Undo commit {sha}", "restore", f"Revert \"{title}\", deploy {f.job} again, then bring back the affected hours.",
            changes=[{"where": files, "what": f"git revert {sha}, then deploy {f.job}", "patch": reverse_patch(r.get("diff", ""))}], impact=self.effects(f"{files}, back to the version before {sha}; {f.job} is deployed again"), recovery=self.recovery(), risks=risks + self.common_risks(),
            validation=[self.check("before", "Did anyone change the same files since?", "no later commit touches them", None, f"{len(later)} later commits", not later, ev)] + self.quota_check()
            + self.trial_hour() + checks,
            rollback={"when": ["The trial hour is off, or any check after the fix still fails 2 hours later"], "how": ["Revert the revert and deploy again", "Restore the previous partitions of the reloaded hours"], "minutes": 20},
            minutes=MIN["commit"] + reload, undo="in about 20 minutes, one more revert", approver=f"Code owner of {f.table} ({self.owner})", evidence=self.cause_ids + [ev], target={"kind": "commit", "sha": sha})
        what = "Pin the previous library version and upgrade again in a test environment" if r.get("libraries") else "Keep the idea of the commit but correct the faulty line"
        forward = Option(
            "Fix it forward with a new commit", "repair", f"{what}, and add {test}.",
            changes=[{"where": files, "what": f"A corrected version of {sha} plus {test}", "patch": "To be written by the code owner. The faulty line:\n" + "\n".join(ln for ln in r.get("diff", "").splitlines() if ln[:1] == "+" and not ln.startswith("+++"))}],
            impact=self.effects(f"{files}, with new code that has not run in production yet; {f.job} is deployed again"), recovery=self.recovery(), risks=[self.risk("Writing and reviewing new code under pressure takes longer and can go wrong", "medium", "medium", "Undo first, fix forward calmly afterwards")] + self.common_risks(),
            validation=self.trial_hour() + checks, rollback={"when": ["The new commit fails the trial hour"], "how": [f"Take option A: undo {sha}"], "minutes": 20}, minutes=MIN["commit"] * 4 + reload,
            undo="in about 20 minutes", approver=f"Code owner of {f.table} ({self.owner})", evidence=self.cause_ids, target={"kind": "commit", "sha": sha, "how": "forward"})
        return [undo, forward, self.contain()]

    def reason(self):
        return f"The version before {self.ref['sha']} worked until {self.fault.onset}. Going back to it is faster and safer than writing new code during an incident."


@handles("schema")
class FollowSchema(Remedy):
    """The source changed a column that our job relies on."""

    def options(self):
        r, f = self.ref, self.fault
        consumer = r.get("consumer") or f.table
        code = self.line.meta(consumer).get("code") or f"the code of {consumer}"
        sql = code.endswith(".sql")
        lines, what = [], []
        for col, new in zip(r["gone"], r["added"] + [None] * len(r["gone"])):
            if new:
                what.append(f"read {new} as {col}")
                lines += [f"-  {col},", f"+  {new} AS {col},"] if sql else [f"+df = df.rename(columns={{\"{new}\": \"{col}\"}})"]
            else:
                what.append(f"{col} is gone without a replacement; agree with the source on a default")
                lines.append(f"# {col} has no replacement: ask the source")
        for col, (was, now) in r["types"].items():
            what.append(f"convert {col} from {now} back to {was}")
            lines += [f"-  {col},", f"+  SAFE_CAST({col} AS {was}) AS {col},"] if sql else [f"+df[\"{col}\"] = convert(df[\"{col}\"], \"{was}\")"]
        renamed = bool(r["gone"] and r["added"])
        guess = [self.risk(f"{r['added'][0]} may not mean exactly the same as {r['gone'][0]} (other unit or format)", "medium", "high", "Compare 100 records with the source's documentation before the reload")] if renamed else []
        reload, checks = self.rerun_minutes(), self.checks_after()
        names = ", ".join(r["gone"] or r["types"])
        adapt = Option(
            f"Teach {consumer} the new schema", "repair", f"In {code}: {'; '.join(what)}. Then rebuild the affected hours.",
            changes=[{"where": code, "what": "; ".join(what), "patch": f"--- a/{code}\n+++ b/{code}\n" + "\n".join(lines) + "\n# Suggested edit. The agent saw the schema, not the whole file."}],
            impact=self.effects(f"{code}; {self.line.meta(consumer).get('job') or consumer} is deployed again"), recovery=self.recovery(), risks=guess + [self.risk("Other readers of the same table may break too", "medium", "medium", f"Tell the owners of everything that reads {r['asset']}")] + self.common_risks(),
            validation=self.quota_check() + self.trial_hour() + checks,
            rollback={"when": ["The trial hour is off, or empty values stay above 1%"], "how": [f"Revert the edit in {code} and deploy again", "Restore the previous partitions of the reloaded hours"], "minutes": 20},
            minutes=MIN["schema"] + reload, undo="in about 20 minutes, one revert", approver=f"Code owner of {consumer} ({self.line.meta(consumer).get('owner') or self.owner})", evidence=self.cause_ids,
            target={"kind": "schema", "asset": r["asset"], "column": (r["gone"] or list(r["types"]))[0]})
        src = self.line.source_of(r["asset"]) or r["asset"]
        ask = Option(
            "Ask the source to undo the change", "restore", f"Ask the owner of {src} to bring back {names} until we are ready. Nothing changes on our side, but the timing is out of our hands.",
            changes=[{"where": src, "what": f"Restore {names} as it was before {self.h.trigger_ts}", "patch": f"Request to the owner of {src}: please restore {names} until we have adapted."}],
            impact=self.effects("nothing on our side; the source changes its schema back"), recovery=self.recovery(), risks=[self.risk("The partner may refuse or take days", "high", "high", "Set a deadline of 2 hours, then take option A")], validation=checks,
            rollback={"when": ["No answer within 2 hours"], "how": ["Take option A"], "minutes": 0}, minutes=240 + reload, undo="not ours to undo", approver=f"Owner of {f.table} ({self.owner})",
            evidence=self.cause_ids, target={"kind": "schema", "asset": r["asset"], "how": "source"})
        return [adapt, ask, self.contain()]

    def reason(self):
        return "The change is in our own code, so we control when it happens. Waiting for the partner would leave the data wrong for longer."


@handles("wait")
class WaitForProvider(Remedy):
    """A partner or the cloud itself is down. Nothing on our side is broken."""

    def options(self):
        r, f = self.ref, self.fault
        who, confirmed = r.get("provider") or r["on"], r.get("confirmed")
        reload, checks = self.rerun_minutes(), self.checks_after()
        wait = Option(
            f"Wait for {who}, then catch up", "wait", f"Change nothing. Follow {who}, and once it has been stable for an hour, load the missed hours in one controlled run.",
            changes=[{"where": f"ticket to {who}", "what": "Report it and ask for an estimate" if not confirmed else "Ask for an estimate", "patch": f"{f.job} has been failing since {f.onset}. Please confirm and tell us when you expect it to be fixed."}],
            impact=self.effects("nothing on our side"), recovery=[f"Wait until {who} has answered normally for 1 hour."] + self.recovery(),
            risks=[self.risk("We cannot influence how long it takes", "high", "medium", "Check every 30 minutes; after 6 hours, decide about option B"),
                   self.risk("Every job catches up at once and overloads the service again", "medium", "medium", f"Catch up at most {REMEDY['parallel_reruns']} hours at a time")] + self.common_risks(),
            validation=[self.check("before", f"Is {r['on']} stable again?", "no errors for 1 hour, and the provider says it is fixed")] + self.quota_check() + self.trial_hour() + checks,
            rollback={"when": ["Errors come back during the catch-up"], "how": ["Stop the catch-up; hours already loaded stay valid"], "minutes": 5}, minutes=60 + reload, undo="nothing to undo",
            approver="On-call data engineer", evidence=self.cause_ids, target={"kind": "wait", "on": r["on"]})
        last = Option(
            "Show yesterday's numbers until it is back", "contain", f"Point {', '.join(self.harm['dashboards']) or 'the reports'} at the last complete load, clearly labelled with its time.",
            changes=[{"where": ", ".join(self.harm["dashboards"]) or "reports", "what": f"Use data up to {shift(f.onset, hours=-1)}", "patch": f"as_of = '{shift(f.onset, hours=-1)}'\nlabel = 'Last complete load'"}],
            impact=self.effects("which load the reports read; no pipeline is touched", reload=False), recovery=["None until the provider is back."], risks=[self.risk("People overlook the label and use old numbers", "medium", "medium", "Put the time in the title")],
            validation=[self.check("after", "Do the reports show the time of the last load?", "yes")], rollback={"when": ["The catch-up is done"], "how": ["Point the reports back at live data"], "minutes": 5},
            minutes=MIN["contain"], undo="at once", approver=f"Owner of {f.table} ({self.owner})", evidence=self.cause_ids[:2], target={"kind": "contain", "assets": self.harm["dashboards"]})
        return [wait, last]

    def reason(self):
        return "Our own configuration did not change and the errors come from outside. Changing a healthy pipeline during someone else's outage only adds a second problem."


@handles("quota")
class MakeRoom(Remedy):
    """A shared cloud quota is used up."""

    def options(self):
        r, f = self.ref, self.fault
        res, limit = r["resource"], r.get("limit") or 0
        slots = int(max(100, round(limit * 0.25, -2)))
        reload, checks = self.rerun_minutes(), self.checks_after()
        own = Option(
            "Reserve capacity for the scheduled jobs", "adjust", f"Set aside {slots} of the {limit:.0f} {res.split('.')[-1]} for scheduled jobs, so other work can no longer starve them. Then catch up.",
            changes=[{"where": "cloud/reservations.json", "what": f"New reservation for scheduled jobs: {slots} {res.split('.')[-1]}", "patch": f"--- a/cloud/reservations.json\n+++ b/cloud/reservations.json\n+  \"scheduled-jobs\": {{\"resource\": \"{res}\", \"reserved\": {slots}, \"assigned_to\": [\"{f.job}\"]}}"}],
            impact=self.effects(f"how {res} is shared: {slots} are set aside, everyone else shares the remaining {limit - slots:.0f}"), recovery=self.recovery(),
            risks=[self.risk(f"Everyone else gets {slots} fewer {res.split('.')[-1]}", "high", "low", "Announce it; review the size after a week"), self.risk("Reserved capacity can cost extra", "medium", "low", "Check the price with the cloud owner first")] + self.common_risks(False),
            validation=[self.check("before", f"Who is using up {res}?", "the heaviest workload of the last 6 hours is known (read-only query on the job history)")] + self.trial_hour() + checks,
            rollback={"when": ["Other teams' jobs start failing"], "how": ["Delete the reservation"], "minutes": 5}, minutes=MIN["quota"] + reload, undo="in about 5 minutes", approver="Cloud platform owner",
            evidence=self.cause_ids, target={"kind": "quota", "resource": res})
        stop = Option(
            "Find and pause the workload that uses it up", "adjust", f"Look up what has been using {res} since {self.h.trigger_ts}, pause it with its owner's agreement, then catch up.",
            changes=[{"where": "the heaviest workload", "what": "Pause it until the scheduled jobs have caught up", "patch": f"Not known yet: the job history is needed to name it.\nResource: {res}, since {self.h.trigger_ts}"}],
            impact=self.effects("one workload that belongs to another team"), recovery=self.recovery(), risks=[self.risk("We may pause something important, because we do not know yet what it is", "medium", "high", "Agree with its owner before pausing")] + self.common_risks(False),
            validation=[self.check("before", "Is the workload identified and its owner informed?", "yes")] + self.trial_hour() + checks, rollback={"when": ["Its owner objects"], "how": ["Resume it"], "minutes": 5},
            minutes=MIN["quota"] + 30 + reload, undo="at once", approver="Cloud platform owner", evidence=self.cause_ids, target={"kind": "quota", "resource": res, "how": "pause"})
        return [own, stop, self.contain()]

    def reason(self):
        return "It works whoever is using up the quota, which we do not know yet, and it stops this from happening again. It can be undone in minutes."


@handles("quarantine")
class IsolateBadData(Remedy):
    """The source sends empty or repeated records."""

    def options(self):
        r, f = self.ref, self.fault
        asset, col, dups = r["asset"], r.get("column"), r.get("duplicates")
        code, src = self.line.meta(asset).get("code") or f"the loader of {asset}", f.source or "the source"
        key = (self.line.meta(asset).get("key_columns") or ["id"])[0]
        sql, reload, checks = code.endswith(".sql"), self.rerun_minutes(), self.checks_after()
        if dups:
            title, what = f"Keep each {key} only once", f"Drop repeated records while loading {asset}: keep the newest row per {key}"
            patch = f"+QUALIFY ROW_NUMBER() OVER (PARTITION BY {key} ORDER BY updated_at DESC) = 1" if sql else f"+df = df.sort_values(\"updated_at\").drop_duplicates(subset=[\"{key}\"], keep=\"last\")"
            risk = self.risk(f"Two real events that share a {key} would be merged into one", "low", "medium", f"Confirm with the owner of {src} that {key} is unique")
        else:
            title, what = f"Set aside records without {col}", f"While loading {asset}, move records with an empty {col} to {asset}_quarantine and hold back publishing until they are repaired"
            patch = f"+WHERE {col} IS NOT NULL   -- the rest goes to {asset}_quarantine" if sql else f"+bad = df[df[\"{col}\"].isna()]\n+save(bad, \"{asset}_quarantine\")\n+df = df.dropna(subset=[\"{col}\"])"
            risk = self.risk("Reports show fewer rows until the source has sent the records again", "high", "medium", "Say so on the dashboards")
        isolate = Option(
            title, "isolate", f"{what}. Ask the owner of {src} to fix the cause{'' if dups else ' and send the records again'}.",
            changes=[{"where": code, "what": what, "patch": f"--- a/{code}\n+++ b/{code}\n{patch}\n# Suggested edit. The agent did not see the whole file."},
                     {"where": f"ticket to the owner of {src}", "what": "Report the bad records", "patch": f"Since {f.onset}, {'records are sent more than once' if dups else f'{col} is empty in many records'}. Please check and {'stop the repeats' if dups else 'send them again'}."}],
            impact=self.effects(f"{code}, one extra filter step" + ("" if dups else f", and a new table {asset}_quarantine")), recovery=self.recovery(), risks=[risk] + self.common_risks(), validation=self.quota_check() + self.trial_hour() + checks,
            rollback={"when": ["Good records end up set aside or dropped"], "how": [f"Remove the filter from {code}", "Load the affected hours again without it"], "minutes": 20}, minutes=MIN["quarantine"] + reload,
            undo="in about 20 minutes; set-aside records are kept", approver=f"Owner of {asset} ({self.owner})", evidence=self.cause_ids, target={"kind": "quarantine", "asset": asset, "column": key if dups else col})
        return [isolate, self.contain()]

    def reason(self):
        return "The cause is at the source and may take time to fix. This protects everything built on the table now, and no record is thrown away."


@handles("unknown")
class LookFirst(Remedy):
    """The cause is not established, so no change is recommended."""

    def options(self):
        f, h = self.fault, self.harm
        steps = [f"Find out what this new line in the log of {x['where']} means: \"{x['quote'][:120]}\"" for x in self.diagnosis.get("leads", []) if x["found_by"] == "log comparison"]
        steps += [f"Compare {f.table} with its input row by row for {f.onset}: which records are missing or extra, and do they have something in common?",
                 f"Check clocks, time zones and partition dates of {f.job or f.table} around {f.onset}.",
                 f"Ask the owners ({', '.join(h['owners']) or self.owner}) about manual changes that were not recorded."]
        steps += [f"Restore access to {s} ({why})." for s, why in self.tools.unavailable.items()]
        look = Option(
            "Investigate before changing anything", "investigate", "The evidence does not support a fix. Do these checks first, then send the package back so the agent can look again.",
            changes=[], impact=["Changes: none.", f"Users: {', '.join(h['dashboards']) or 'reports'} {'stays' if len(h['dashboards']) == 1 else 'stay'} wrong while we look, so take option B at the same time.", f"Teams to ask: {', '.join(h['owners']) or self.owner}."],
            recovery=["Not planned yet: it depends on the cause."], risks=[self.risk("The incident goes on while we look", "high", "medium", f"Take option B in the meantime. {h['if_nothing_is_done']}")],
            validation=[self.check("before", s, "answered") for s in steps] + self.checks_after(), rollback={"when": ["Nothing is changed"], "how": ["Nothing to undo"], "minutes": 0}, minutes=0, undo="nothing to undo",
            approver="On-call data engineer", evidence=[t["evidence"] for t in h["tables"] if t.get("evidence")][:3], target={"kind": "none"})
        return [look, self.contain()]

    def reason(self):
        return "A wrong fix can do more harm than the incident. We would rather say \"we do not know yet\" than guess."


def _short(key: str) -> str:
    return key if len(key) < 44 else key.split(":")[0]
