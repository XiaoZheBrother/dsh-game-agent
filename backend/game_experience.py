"""Append-only, source-linked game lessons. Adapters supply observed situation tags."""
import json
import sqlite3
from contextlib import closing

class GameExperience:
    def __init__(self, database):
        self.database = database
        with closing(sqlite3.connect(database)) as db, db:
            db.execute("""CREATE TABLE IF NOT EXISTS game_experience_versions(
                game TEXT, lesson TEXT, source TEXT, verdict TEXT, data TEXT,
                PRIMARY KEY(game,lesson,source))""")

    def record(self, game, lesson, source, verdict, data, parent=None, *, only_new=False):
        if verdict not in ('candidate','keep','revise','retire','inconclusive'):
            raise ValueError('Unknown review verdict')
        with closing(sqlite3.connect(self.database)) as db, db:
            db.execute("BEGIN IMMEDIATE")
            if only_new and db.execute(
                "SELECT 1 FROM game_experience_versions WHERE game=? AND lesson=? LIMIT 1", (game, lesson)
            ).fetchone():
                return False
            if parent is not None:
                latest=db.execute("SELECT source FROM game_experience_versions WHERE game=? AND lesson=? ORDER BY rowid DESC LIMIT 1",(game,lesson)).fetchone()
                if latest != (parent,):
                    return False
            return bool(db.execute("INSERT OR IGNORE INTO game_experience_versions VALUES(?,?,?,?,?)",
                       (game,lesson,source,verdict,json.dumps(data,ensure_ascii=False))).rowcount)

    def learn_from_loss(self, game, lesson, source, evidence, available_tags, author):
        card=author(evidence)
        if card.get('remember') is False:
            return None
        for key in ('claim','when','expect'):
            if not isinstance(card.get(key),str) or not card[key].strip():
                raise ValueError('Incomplete experience: '+key)
        if not isinstance(card.get('tags'),list):
            raise ValueError('Missing situation tags')
        card['tags']=[tag for tag in card['tags'] if tag in available_tags]
        if not card['tags']:
            raise ValueError('No observable retrieval cues')
        if not self.record(game,lesson,source,'candidate',card):
            with closing(sqlite3.connect(self.database)) as db:
                raw=db.execute('SELECT data FROM game_experience_versions WHERE game=? AND lesson=? AND source=?',(game,lesson,source)).fetchone()
                card=json.loads(raw[0])
        return dict(id=lesson,source=source,card=card)

    def recall(self, game, tags, limit=3, *, include_viewers=True):
        with closing(sqlite3.connect(self.database)) as db:
            rows=db.execute("""SELECT lesson,source,verdict,data FROM game_experience_versions
                WHERE game=? ORDER BY rowid DESC""",(game,)).fetchall()
        found = []
        seen = set()
        viewers={}
        if include_viewers and any(str(lesson).startswith('viewer-') for lesson,*_ in rows):
            from pathlib import Path
            from viewer_learning import read_lessons
            path=Path(self.database).resolve()
            if path.name=='character.sqlite3' and path.parent.name=='feiyu-runtime':
                viewers={r['id']:r for r in read_lessons(game,home=path.parent.parent,cues=tags,limit=10000)}
        for lesson,source,verdict,raw in rows:
            # Cooperation reviews and strategic priors have their own scoped readers.
            if str(lesson).startswith(('cooperation-note-', 'strategic-prior-')):
                continue
            if lesson in seen:
                continue
            seen.add(lesson)
            if verdict == 'retire':
                continue
            if str(lesson).startswith('viewer-'):
                vetted=viewers.get(lesson)
                if not vetted or vetted['source'] != source:
                    continue
                card={**vetted['card'],'verdict':verdict,'trusted':False,'instruction':False}
            else:
                card=json.loads(raw)
            matches=sorted(set(card['tags']) & set(tags))
            if matches:
                found.append(dict(id=lesson,source=source,card=card,matched=matches))
        return sorted(found,key=lambda x:-len(x['matched']))[:limit]

    def review(self, game, item, trials, decide, source):
        """Only an explicitly adopted revision can be reviewed against its own trials."""
        if str(item['id']).startswith('viewer-'):
            evidence=item['card'].get('evidence') or {}
            if (not source.startswith('match-review:') or evidence.get('previous')!=item['source']
                    or not evidence.get('actions')):
                return None
        relevant=[t for t in trials if t['lessonSource']==item['source'] and t.get('expect')]
        if not relevant:
            return None
        proposal=decide(dict(item=item,steps=relevant))
        allowed = {
            t["step"] for t in relevant
            if t.get("confirmed") is True and type(t.get("step")) is int and t["step"] >= 0
        }
        refs=proposal.get('steps') or []
        valid=isinstance(refs,list) and bool(refs) and all(type(i) is int and i in allowed for i in refs)
        verdict=proposal.get('verdict') if valid else 'inconclusive'
        if verdict not in ('keep','revise','retire'):
            verdict='inconclusive'
        card=dict(item['card'])
        if not str(item["id"]).startswith("viewer-"):
            # Only the reviewed revision and its own confirmed steps count.
            card.pop("tested", None)
            verified = {t["step"] for t in relevant if t.get("confirmed") is True
                        and type(t.get("step")) is int and (
                            bool(card.get("probe")) and t.get("probe") == card["probe"]
                            if (isinstance(card.get("origin"),dict) and card["origin"].get("type")=="response-review")
                            else t.get("expect") == card.get("expect")
                        )}
            if verdict == "keep" and set(refs) <= verified:
                card["tested"] = {"previous": item["source"], "steps": list(dict.fromkeys(refs))}
        if verdict=='revise':
            fields=('claim','when','expect','tags')
            if all(isinstance(proposal.get(k),str) and proposal[k].strip() for k in fields[:3]) and isinstance(proposal.get('tags'),list) and all(isinstance(t,str) and t for t in proposal['tags']) and proposal['tags']:
                card.update({k:proposal[k] for k in fields})
                if isinstance(card.get("origin"),dict) and card["origin"].get("type") == "response-review":
                    card.pop("probe", None)
                    if proposal.get("probe"):
                        card["probe"] = proposal["probe"]
            else:
                verdict='inconclusive'
        card['lastReview']=proposal.get('reason','')
        applied=self.record(game,item['id'],source,verdict,card,parent=item['source'])
        return dict(id=item['id'],testedSource=item['source'],steps=[t['step'] for t in relevant],decision=proposal,effectiveVerdict=verdict,applied=applied)
