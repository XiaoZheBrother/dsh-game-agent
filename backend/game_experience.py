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

    def record(self, game, lesson, source, verdict, data, parent=None):
        if verdict not in ('candidate','keep','revise','retire','inconclusive'):
            raise ValueError('Unknown review verdict')
        with closing(sqlite3.connect(self.database)) as db, db:
            db.execute("BEGIN IMMEDIATE")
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

    def recall(self, game, tags, limit=3):
        with closing(sqlite3.connect(self.database)) as db:
            rows=db.execute("""SELECT lesson,source,verdict,data FROM game_experience_versions
                WHERE game=? ORDER BY rowid DESC""",(game,)).fetchall()
        found=[];seen=set()
        for lesson,source,verdict,raw in rows:
            if lesson in seen:continue
            seen.add(lesson)
            if verdict=='retire':continue
            card=json.loads(raw)
            matches=sorted(set(card['tags']) & set(tags))
            if matches:
                found.append(dict(id=lesson,source=source,card=card,matched=matches))
        return sorted(found,key=lambda x:-len(x['matched']))[:limit]

    def review(self, game, item, trials, decide, source):
        """Only an explicitly adopted revision can be reviewed against its own trials."""
        relevant=[t for t in trials if t['lessonSource']==item['source'] and t.get('expect')]
        if not relevant:
            return None
        proposal=decide(dict(item=item,steps=relevant))
        allowed={t['step'] for t in relevant if t.get('confirmed')}
        refs=proposal.get('steps') or []
        valid=isinstance(refs,list) and bool(refs) and all(type(i) is int and i in allowed for i in refs)
        verdict=proposal.get('verdict') if valid else 'inconclusive'
        if verdict not in ('keep','revise','retire'):
            verdict='inconclusive'
        card=dict(item['card'])
        if verdict=='revise':
            fields=('claim','when','expect','tags')
            if all(isinstance(proposal.get(k),str) and proposal[k].strip() for k in fields[:3]) and isinstance(proposal.get('tags'),list) and all(isinstance(t,str) and t for t in proposal['tags']) and proposal['tags']:
                card.update({k:proposal[k] for k in fields})
            else:
                verdict='inconclusive'
        card['lastReview']=proposal.get('reason','')
        applied=self.record(game,item['id'],source,verdict,card,parent=item['source'])
        return dict(id=item['id'],testedSource=item['source'],steps=[t['step'] for t in relevant],decision=proposal,effectiveVerdict=verdict,applied=applied)
