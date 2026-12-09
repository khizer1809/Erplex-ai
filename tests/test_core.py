"""Tests for the safety checks, totals and memory removal. Run from the project folder: python -m unittest tests.test_core
No ERP or AI calls. Needs the files made by ingest.py (columns.json, chroma_db)."""
import json
import io
import openpyxl
import pathlib
import shutil
import subprocess
import os
import sys
import tempfile
import unittest
from unittest import mock
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))   # the project folder

import auth
import config
import context as conversation
import fields
import ingest
import llm
import rag
import refresh
import schedules
import search
import sql_guard
import storage

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))   # the project folder
M, QUOTE = config.TABLE, "tabQuote Record"
JOIN = f"FROM `{M}` p JOIN `{QUOTE}` c ON c.parent = p.name AND c.parentfield = 'quote'"
GOOD = [
    f"SELECT contact_status, COUNT(*) AS total FROM `{M}` GROUP BY contact_status ORDER BY total DESC",
    f"SELECT COALESCE(NULLIF(p.city, ''), 'Not specified') AS `City`, COUNT(*) AS `Total` FROM `{M}` p GROUP BY 1 ORDER BY `Total` DESC",
    f"SELECT p.city AS town, COUNT(*) AS n {JOIN} GROUP BY town HAVING n > 5 ORDER BY n DESC",
    f"SELECT pr.project_name, COUNT(*) AS total_quotes FROM `{QUOTE}` c JOIN `tabProject` pr ON pr.name = c.site_name "
    "WHERE c.parentfield = 'quote' GROUP BY pr.project_name ORDER BY total_quotes DESC LIMIT 5",
    f"SELECT DISTINCT p.company_name, p.city {JOIN} WHERE c.status = 'Shortlisted' AND p.city LIKE '%Lakeside%'",
    f"SELECT p.company_name, p.city {JOIN} AND c.status IN ('Requested', 'Received') ORDER BY p.city, p.company_name",
]
BAD = [
    "SELECT owner FROM `tabProject`",
    "SELECT owner AS owner FROM `tabProject`",
    "SELECT project_name AS owner FROM `tabProject` WHERE owner > 0",
    "SELECT project_name AS x FROM `tabProject` ORDER BY owner",
    f"SELECT p.name FROM `{M}` p JOIN `{QUOTE}` c ON c.parent = p.name OR 1 = 1",
    f"SELECT p.name FROM `{M}` p JOIN `{QUOTE}` c ON NOT (c.parent = p.name)",
    f"SELECT p.name FROM `{M}` p, `{QUOTE}` c",
    f"SELECT name FROM `{M}` WHERE name IN (SELECT parent FROM `{QUOTE}`)",
    f"SELECT name FROM `{M}` UNION SELECT name FROM `{QUOTE}`",
    f"SELECT * FROM `{M}`",
    f"SELECT CURRENT_USER() FROM `{M}`",
    f"SELECT VERSION() FROM `{M}`",
    f"SELECT DATABASE() FROM `{M}`",
    f"SELECT @@version FROM `{M}`",
    f"DELETE FROM `{M}`",
]


def read(name):
    with open(os.path.join(BASE, name), encoding="utf8") as f:
        return f.read()


def erp_script(sql, user="api@example.com", allowed=(), can_read=True):
    """Runs the ERP Server Script with a stand-in `frappe`; returns True if it would execute the query."""
    src = read(os.path.join("webpage", "rag_run_sql_server_script.py"))
    for name, value in {"__TABLES__": repr(sorted(t.lower() for t in config.ALLOWED_TABLES)), "__API_USER__": "api@example.com",
                        "__DOCTYPE__": config.DOCTYPE, "__ALLOWED_USERS__": repr(list(allowed))}.items():
        src = src.replace(name, value)
    ran = []

    def get_list(doctype, limit_page_length):
        if not can_read:
            raise PermissionError(doctype)

    class Frappe:
        form_dict, response = {"sql": sql}, {}
        session = type("S", (), {"user": user})
        db = type("D", (), {"sql": staticmethod(lambda q, as_dict: ran.append(q)), "get_list": staticmethod(get_list)})

        @staticmethod
        def throw(message):
            raise PermissionError(message)

    try:
        exec(src, {"frappe": Frappe})
    except PermissionError:
        return False
    return bool(ran)


class SqlGuard(unittest.TestCase):
    def test_allows_normal_queries(self):
        for q in GOOD:
            with self.subTest(q):
                sql_guard.validate(q)

    def test_rejects(self):
        for q in BAD:
            with self.subTest(q), self.assertRaises(sql_guard.SQLRejected):
                sql_guard.validate(q)

    def test_project_amount_columns_are_open_to_everyone(self):
        sql_guard.validate("SELECT project_name, list_price FROM `tabProject`")

    def test_table_list_is_fixed(self):
        with mock.patch.object(config, "ALLOWED_TABLES", {config.TABLE}), self.assertRaises(sql_guard.SQLRejected):
            sql_guard.validate("SELECT project_name FROM `tabProject`")

    def test_no_row_limit_is_added(self):
        self.assertNotIn("LIMIT", sql_guard.validate(f"SELECT company_name FROM `{M}`"))
        self.assertIn("LIMIT 5", sql_guard.validate(f"SELECT company_name FROM `{M}` LIMIT 5"))

    def test_today_is_the_us_day_not_the_database_clock(self):
        from datetime import datetime
        from zoneinfo import ZoneInfo
        late = datetime(2026, 12, 1, 0, 8, tzinfo=ZoneInfo("Asia/Kolkata")).astimezone(ZoneInfo(config.TIMEZONE))
        with mock.patch.object(config, "now", return_value=late):
            out = sql_guard.validate(f"SELECT NOW() AS t, DATE_SUB(CURDATE(), INTERVAL 1 DAY) AS y FROM `{M}` WHERE creation > CURRENT_DATE")
        self.assertIn("'2026-11-30 12:38:00'", out)
        self.assertIn("> '2026-11-30'", out)
        for clock in ("CURRENT_DATE", "CURDATE", "NOW(", "CURRENT_TIMESTAMP"):
            self.assertNotIn(clock, out)

    def test_group_by_alias_never_reaches_a_hidden_column(self):
        out = sql_guard.validate("SELECT project_name AS owner, COUNT(*) AS n FROM `tabProject` GROUP BY owner")
        self.assertIn("GROUP BY `project_name`", out)


class ErpScript(unittest.TestCase):
    def test_runs_validated_queries(self):
        for q in GOOD:
            with self.subTest(q):
                self.assertTrue(erp_script(sql_guard.validate(q)))

    def test_who_may_run_queries(self):
        q, who = sql_guard.validate(GOOD[0]), "someone@example.com"
        self.assertTrue(erp_script(q, user=who))
        self.assertTrue(erp_script(q, user=who, allowed=[who]))
        self.assertFalse(erp_script(q, user=who, allowed=["other@example.com"]))
        self.assertFalse(erp_script(q, user=who, can_read=False))

    def test_rejects_other_tables(self):
        for q in ["select * from __global_search, `tabProject`",
                  "select content as `tabProject` from __global_search",
                  "select name from `tabProject`, secrets",
                  "select name from `tabProject` p, secrets",
                  "select name from `tabProject` as p, secrets",
                  "select name from `tabProject` use index (name), secrets",
                  "select name from `tabProject` p join `tabProject` q on q.name = p.name, secrets",
                  "select name from (`tabProject`, secrets)",
                  "select name from `tabProject` join secrets on 1",
                  "select (select password from secrets) from `tabProject`",
                  "select name from `tabUser`",
                  "select name from other.`tabProject`",
                  "select 1"]:
            with self.subTest(q):
                self.assertFalse(erp_script(q))


class Pivot(unittest.TestCase):
    def test_totals_counts_only(self):
        rows = [{"City": c, "Total": 10, "Discussed": 4, "Percent": 40} for c in ("a", "b")]
        out, pivot = rag.to_pivot(rows)
        self.assertTrue(pivot)
        self.assertEqual(out[-1], {"City": "Grand Total", "Grand Total": 20, "Discussed": 8, "Percent": None})

    def test_digit_strings_are_not_counts(self):
        rows = [{"company": "A", "zip": "75001", "p1": "5551110000", "p2": "5552220000"}]
        self.assertEqual(rag.to_pivot(rows), (rows, False))

    def test_large_results_are_totalled_over_every_row(self):
        rows = [{"City": str(i), "a": 1, "b": 1, "c": 1} for i in range(40000)]
        out, pivot = rag.to_pivot(rows)
        self.assertTrue(pivot)
        self.assertEqual((len(out), out[-1]["a"], out[-1]["Grand Total"]), (40001, 40000, 120000))


class CallsAndQuotes(unittest.TestCase):
    JOINED = (f"FROM `{M}` p JOIN `tabCall Status Partner Directory Mod Tracker` m ON m.parent = p.name AND m.parentfield = "
              "'call_status_mod_tracker' LEFT JOIN `tabQuote Record` c ON c.parent = p.name AND c.parentfield = 'quote' ")

    def test_repeated_rows_are_rejected(self):
        for what in ("COUNT(*)", "COUNT(m.name)", "SUM(c.status = 'Received')"):
            sql = sql_guard.validate(f"SELECT m.modified_by1, {what} AS n {self.JOINED} GROUP BY m.modified_by1")
            with self.subTest(what), self.assertRaises(sql_guard.SQLRejected):
                rag.check_business_rules("calls and quotes", sql)
        rag.check_business_rules("calls and quotes", sql_guard.validate(
            f"SELECT m.modified_by1, COUNT(DISTINCT m.name) AS n {self.JOINED} GROUP BY m.modified_by1"))

    def test_the_rule_in_the_glossary_passes_every_check(self):
        rule = next(r for r in json.loads(read(os.path.join("data", "glossary.json"))) if "calls together with quotes" in r)
        rag.check_business_rules("calls and quotes", sql_guard.validate(rule[rule.index("SELECT "):]))

    def test_calls_and_quotes_get_column_totals_only(self):
        rows = [{"Who": w, "Calls": 5, "Quotes Requested": 1, "Quotes Received": 2} for w in ("a", "b")]
        out, pivot = rag.to_pivot(rows)
        self.assertTrue(pivot)
        self.assertEqual(out[-1], {"Who": "Grand Total", "Calls": 10, "Quotes Requested": 2, "Quotes Received": 4})


class ClearPrompt(unittest.TestCase):
    def state(self, **changes):
        base = {**conversation.new_state(), "subject": "calls", "group_by": ["account manager"],
                "date": {"label": "today", "from": "2026-12-01", "to": "2026-12-01"}}
        return {**base, **changes}

    def test_quote_accepted_means_received(self):
        for said in ("quote accepted", "quotes accepted", "accepted quotes", "quote acceptance", "quote received"):
            with self.subTest(said):
                self.assertEqual(conversation.team_terms(said), "quotes received")
        got = conversation.merge(self.state(metrics=["total calls"]), {"metrics": ["total calls", "quote request", "quote accepted"]},
                                 "add the quote request and quote accepted")
        self.assertEqual(got["metrics"], ["total calls", "quotes requested", "quotes received"])

    def test_the_prompt_reads_as_one_sentence(self):
        text = conversation.render(self.state(metrics=["total calls", "quotes received", "onboarding score"],
                                              show="organization name"))
        self.assertEqual(text, "Show total calls, quotes received and onboarding score for 2026-12-01 (today), grouped by "
                               "account manager and organization name. The onboarding score is each organization's "
                               "own total score")
        self.assertTrue(conversation.render(self.state(show="top 5")).endswith(". Also: top 5"))

    def test_quotes_counted_by_date_ignore_the_status(self):
        sql = ("SELECT COUNT(DISTINCT CASE WHEN {} c.quote_received_date = '2026-12-01' THEN c.name END) AS n " + CallsAndQuotes.JOINED
               + "WHERE m.modified_date = '2026-12-01'")
        for status in ("c.status = 'Received' AND", "c.status = 'Selected' AND", "c.status IN ('Received') AND"):
            with self.subTest(status), self.assertRaises(sql_guard.SQLRejected):
                rag.check_business_rules("calls and quotes received", sql_guard.validate(sql.format(status)))
        rag.check_business_rules("calls and quotes received", sql_guard.validate(sql.format("")))
        rag.check_business_rules("selected quotes received today", sql_guard.validate(sql.format("c.status = 'Selected' AND")))


class OnboardingScoring(unittest.TestCase):
    JOIN = (f"FROM `{M}` p JOIN `tabOnboarding Scoring Child` s ON s.parent = p.name AND s.parentfield = 'onboarding_scoring'")

    def test_the_total_row_cannot_be_counted_twice(self):
        bad = sql_guard.validate(f"SELECT p.company_name, SUM(s.scoring) AS `Total Score` {self.JOIN} GROUP BY p.company_name")
        with self.assertRaises(sql_guard.SQLRejected):
            rag.check_business_rules("onboarding score", bad)

    def test_the_patterns_in_the_glossary_pass_every_check(self):
        rule = next(r for r in json.loads(read(os.path.join("data", "glossary.json"))) if "onboarding scoring:" in r)
        pattern = rule[rule.index("SELECT "):rule.index("ORDER BY s.scoring DESC")]
        for sql in (pattern, f"SELECT p.company_name, MAX(s.scoring) AS `Total Score` {self.JOIN.replace('JOIN', 'LEFT JOIN')} "
                             "AND s.evaluation_parameter = 'Total' GROUP BY p.name, p.company_name"):
            checked = sql_guard.validate(sql)
            rag.check_business_rules("onboarding score", checked)
            self.assertTrue(erp_script(checked))

    def test_scores_are_never_added_up(self):
        rows = [{"Organization": o, "Total Calls": 2, "Quotes Received": 1, "Total Score": 40, "Maximum Score": 50} for o in ("a", "b")]
        out, _ = rag.to_pivot(rows)
        self.assertEqual((out[-1]["Total Score"], out[-1]["Maximum Score"], out[-1]["Grand Total"]), (None, None, 4))
        one_count = [{"Organization": o, "Calls": 2, "Total Score": 40, "Maximum Score": 50} for o in ("a", "b")]
        out, _ = rag.to_pivot(one_count)   # one count column: a total row, but no column that only repeats it
        self.assertEqual(out[-1], {"Organization": "Grand Total", "Calls": 4, "Total Score": None, "Maximum Score": None})
        only_scores = [{"Organization": o, "Total Calls": 2, "Total Score": 40, "Maximum Score": 50} for o in ("a", "b")]
        self.assertEqual(rag.to_pivot(only_scores), (only_scores, False))

    def test_command_words_are_not_turned_into_filters(self):
        values = {"p.city": [["Hillview", 5]], "p.lead_source": [["Organisers_Agencies", 9]]}
        with mock.patch.object(rag.grounding, "_values", values):
            self.assertEqual(rag.grounding.hints("and also add the onboarding scoring for each of it"), [])
            self.assertEqual(rag.grounding.hints("leads in Hillview"), ["- p.city: 'Hillview'"])


class Memory(unittest.TestCase):
    def test_forget_only_the_named_memory(self):
        old = storage.DB_PATH
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as d:
            storage.DB_PATH = os.path.join(d, "t.db")
            try:
                storage.init()
                for text in ("first the rule", "second the rule", "third the rule"):
                    storage.add_memory("u", text)
                second = storage.list_memories("u")[1]["id"]
                storage.add_memory("other", "not yours")
                theirs = storage.list_memories("other")[0]["id"]
                self.assertEqual(storage.forget("u", f"the Lakeside rule {second}"), [])
                self.assertEqual(storage.forget("u", f"[{theirs}]"), [])
                self.assertEqual(storage.forget("u", f"[{second}]"), ["second the rule"])
                self.assertEqual(len(storage.list_memories("u")), 2)
            finally:
                storage.DB_PATH = old


class QueriesRunAsTheUser(unittest.TestCase):
    def reply(self, status, body):
        return mock.Mock(status_code=status, text="", json=lambda: body)

    def run_sql(self, post_status, whoami):
        with mock.patch.object(auth.requests, "post", return_value=self.reply(post_status, {"message": [1]})) as post, \
                mock.patch.object(auth.requests, "get", return_value=self.reply(200, {"message": whoami})), \
                mock.patch.object(auth.audit, "info") as log:
            try:
                return auth.run_sql("select 1", {"user": "u@example.com", "cookies": {"sid": "abc"}})
            finally:
                self.sent, self.logged = post.call_args.kwargs, log.call_args_list[0].args

    def test_uses_their_session_not_the_api_key_and_logs_them(self):
        self.assertEqual(self.run_sql(200, "u@example.com"), [1])
        self.assertEqual(self.sent["cookies"], {"sid": "abc"})
        self.assertNotIn("headers", self.sent)
        self.assertIn("u@example.com", self.logged)

    def test_expired_and_forbidden(self):
        with self.assertRaises(auth.SessionExpired):
            self.run_sql(403, "Guest")
        with self.assertRaises(auth.NotPermitted):
            self.run_sql(403, "u@example.com")


class SwapSearchData(unittest.TestCase):
    def test_old_data_survives_a_failed_rebuild(self):
        import chromadb
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as d:
            client = chromadb.PersistentClient(path=d)
            ids, vectors = ["doctype:overview", "b"], [[1.0, 0.0], [0.0, 1.0]]
            meta = [{"kind": "x"}] * 2
            ingest.replace_collection(client, ids, ["one", "two"], meta, vectors)
            with self.assertRaises(Exception):
                ingest.replace_collection(client, ids, ["new", "new"], meta, vectors[:1])   # bad embeddings
            self.assertEqual(client.get_collection(config.COLLECTION).get(ids=["b"])["documents"], ["two"])
            ingest.replace_collection(client, ids, ["new", "newer"], meta, vectors)
            self.assertEqual(client.get_collection(config.COLLECTION).get(ids=["b"])["documents"], ["newer"])
            self.assertEqual([c.name for c in client.list_collections()], [config.COLLECTION])


class HybridSearch(unittest.TestCase):
    DOCS = {"a": "Column `city`: town of the company", "b": "Column `website`: web address", "r": "BUSINESS RULE website"}

    def collection(self):
        col = mock.Mock()
        col.get.return_value = {"ids": ["a", "b"], "documents": [self.DOCS["a"], self.DOCS["b"]]}
        col.query.return_value = {"ids": [["a", "b"]]}
        return col

    def test_keywords(self):
        docs = list(self.DOCS.values())[:2]
        self.assertEqual(search.keyword_rank("Which companies have a website?", docs)[0], 1)
        self.assertEqual(search.keyword_rank("nothing relevant", docs), [])
        self.assertEqual(search.keyword_rank("website", []), [])
        self.assertIn("rejected", search.words("rejected_reason"))

    def test_fusion_prefers_items_found_by_both(self):
        self.assertEqual(search.fuse(["x", "y"], ["y", "z"])[0], "y")

    def test_reranker_decides_the_order_and_rules_are_not_searched(self):
        col = self.collection()
        with mock.patch.object(config, "RERANK_MODEL", "a-model"), \
                mock.patch.object(search, "rerank", lambda q, texts: list(range(len(texts)))[::-1]):
            out = search.search(col, "website", [0.0], 2)
        self.assertEqual(out, [self.DOCS["a"], self.DOCS["b"]])   # fused order is b, a; the re-ranker reverses it
        self.assertEqual(col.query.call_args.kwargs["where"], search.SKIP)

    def test_server_still_starts_if_the_model_cannot_load(self):
        with mock.patch.object(config, "RERANK_MODEL", "a-model"), mock.patch.object(search, "rerank", side_effect=OSError("model missing")):
            search.warm_up()
        with mock.patch.object(config, "RERANK_MODEL", ""), mock.patch.object(search, "rerank") as model:
            search.warm_up()
        model.assert_not_called()

    def test_still_answers_if_the_reranker_fails(self):
        with mock.patch.object(config, "RERANK_MODEL", "a-model"), mock.patch.object(search, "rerank", side_effect=OSError("model missing")):
            self.assertEqual(search.search(self.collection(), "website", [0.0], 1), [self.DOCS["b"]])


class RateLimit(unittest.TestCase):
    LIMITED = mock.Mock(status_code=429, headers={"retry-after": "5"},
                        raise_for_status=mock.Mock(side_effect=OSError("429")))
    OK = mock.Mock(status_code=200, headers={}, json=lambda: {"choices": [{"message": {"content": " hi "}}]})

    def call(self, replies, **kw):
        with mock.patch.object(config, "LLM_VIA_ERP", False), \
                mock.patch.object(llm.requests, "post", side_effect=replies), \
                mock.patch.object(llm.time, "sleep") as sleep:
            try:
                return llm.cloud_chat([], **kw)
            finally:
                self.slept = [c.args[0] for c in sleep.call_args_list]

    def test_waits_then_answers(self):
        self.assertEqual(self.call([self.LIMITED, self.LIMITED, self.OK]), "hi")
        self.assertEqual(self.slept, [5.0, 5.0])

    def test_gives_up_after_the_time_allowed(self):
        with self.assertRaises(llm.Busy):
            self.call([self.LIMITED] * 40, max_wait=13)
        self.assertEqual(self.slept, [5.0, 5.0])

    def test_a_dead_service_is_reported_not_guessed_around(self):
        with mock.patch.object(llm.requests, "post", side_effect=OSError("ssl")), mock.patch.object(llm.time, "sleep"), \
                mock.patch.object(config, "LLM_VIA_ERP", False), self.assertRaises(llm.Unavailable):
            llm.cloud_chat([])
        down = llm.Unavailable("500 for url: https://secret.example/api")
        with mock.patch.object(rag, "cloud_chat", side_effect=down):
            with self.assertRaises(llm.Unavailable):   # "Hi" must not be treated as a request for the last report
                rag.route("Hi", [], {})
            self.assertNotIn("http", rag.write_answer("calls", [{"calls": 1}]))

    def test_a_busy_service_is_reported_not_hidden(self):
        with mock.patch.object(rag, "cloud_chat", side_effect=llm.Busy("429")), self.assertRaises(llm.Busy):
            rag.sql_llm([])


class NewFields(unittest.TestCase):
    """A field is added in a pretend ERP; files and search data live in a temporary folder."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(self.tmp.cleanup)
        field = lambda n: {"fieldname": n, "label": n.title(), "fieldtype": "Data"}
        self.docs = [{"name": config.DOCTYPE, "fields": [field("city")]}]
        self.embedded = []

        def embed(texts):
            self.embedded += texts
            return [[1.0, float(len(t) % 7)] for t in texts]

        patches = [mock.patch.object(config, "CHROMA_DIR", self.tmp.name), mock.patch.object(ingest, "BASE", self.tmp.name),
                   mock.patch.object(ingest, "fetch_meta", lambda *a: self.docs), mock.patch.object(ingest, "fetch_lookups", dict),
                   mock.patch.object(ingest, "DESC", {}), mock.patch.object(refresh, "embed_documents", embed),
                   mock.patch.object(refresh.log, "info")]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)
        import chromadb
        items, tables, links = ingest.build_documents(self.docs, {})
        ids, texts, metas = (list(x) for x in zip(*items))
        client = chromadb.PersistentClient(path=self.tmp.name)
        ingest.replace_collection(client, ids, texts, metas, embed(texts))
        refresh._write_json("columns.json", {"parent": M, "tables": {t: sorted(c) for t, c in tables.items()}, "lookups": links})
        refresh._write_json("field_descriptions.json", {M: {"city": "hand written"}})
        self.docs[0]["fields"].append(field("budget_note"))
        self.embedded.clear()
        self.col = client.get_collection(config.COLLECTION)

    def model(self, reply):
        return mock.patch.object(refresh.llm, "cloud_chat", side_effect=reply if isinstance(reply, Exception) else None,
                                 return_value=None if isinstance(reply, Exception) else reply)

    def test_new_field_is_described_embedded_and_allowed(self):
        with self.model('{"budget_note": "Notes about budget.", "city": "overwritten?"}') as chat:
            self.assertEqual(refresh.refresh(), [f"{M}.budget_note"])
            self.assertEqual(refresh.refresh(), [])               # nothing left to do
            self.assertEqual(chat.call_count, 1)
        self.assertIn("budget_note", refresh._read_json("columns.json")["tables"][M])
        self.assertEqual(refresh._read_json("field_descriptions.json")[M]["city"], "hand written")
        self.assertIn("Notes about budget.", self.col.get(ids=["field:budget_note"])["documents"][0])
        self.assertLess(len(self.embedded), self.col.count())     # only what changed was embedded

    def test_field_is_added_even_if_the_model_fails_and_described_later(self):
        with self.model(llm.Busy("429")):
            refresh.refresh()
        self.assertIn("budget_note", refresh._read_json("columns.json")["tables"][M])
        with self.model('{"budget_note": "Later."}'):
            self.assertEqual(refresh.refresh(), [f"{M}.budget_note"])
        self.assertIn("Later.", self.col.get(ids=["field:budget_note"])["documents"][0])

    def test_failed_embedding_changes_nothing_and_is_retried(self):
        with self.model('{"budget_note": "x"}'), mock.patch.object(refresh, "embed_documents", side_effect=OSError("embedding service down")):
            self.assertIsNone(refresh.check(force=True))
        self.assertNotIn("budget_note", refresh._read_json("columns.json")["tables"][M])

    def test_runs_at_most_once_per_interval(self):
        with mock.patch.object(refresh, "refresh", return_value=[]) as run, mock.patch.object(refresh, "_last", 0.0):
            refresh.check()
            refresh.check()
        self.assertEqual(run.call_count, 1)


class ConversationState(unittest.TestCase):
    TODAY = __import__("datetime").date(2026, 12, 1)   # a Tuesday

    def say(self, state, message, **changes):
        with mock.patch.object(config, "now", return_value=mock.Mock(date=lambda: self.TODAY)):
            return conversation.merge(state, changes, message)

    def start(self):
        return self.say(None, "calls yesterday by account manager", subject="calls", date="yesterday",
                        group_by=["account manager"])

    def test_dates_are_worked_out_by_code(self):
        r = lambda t: (conversation.resolve_date(t, self.TODAY) or {}).get
        for token, want in [("today", ("2026-12-01",) * 2), ("yesterday", ("2026-11-30",) * 2),
                            ("last week", ("2026-11-23", "2026-11-29")), ("this week", ("2026-11-30", "2026-12-01")),
                            ("last month", ("2026-11-01", "2026-11-30")), ("last 7 days", ("2026-11-24", "2026-12-01")),
                            ("2026-11-30 to 2026-11-01", ("2026-11-01", "2026-11-30"))]:
            with self.subTest(token):
                self.assertEqual((r(token)("from"), r(token)("to")), want)
        self.assertIsNone(conversation.resolve_date("sometime", self.TODAY))

    def test_new_subject_keeps_date_and_grouping(self):
        s = self.say(self.start(), "what about quote requests?", subject="quotes", metrics=["quote requests"])
        self.assertEqual((s["subject"], s["date"]["from"], s["group_by"]), ("quotes", "2026-11-30", ["account manager"]))

    def test_the_router_cannot_drop_or_invent_values(self):
        s = self.say(self.start(), "quote requests", subject="quotes", date="today", group_by=["status"],
                     filters={"status": "Requested", "city": "Riverton"}, remove=["date", "group_by"])
        self.assertEqual((s["date"]["from"], s["group_by"], s["filters"]), ("2026-11-30", ["account manager"], {}))

    def test_replace_and_remove(self):
        s = self.say(self.start(), "only alex", filters={"account manager": "alex"})
        self.assertEqual(s["filters"], {"account manager": "alex"})
        s = self.say(s, "group by city instead", group_by=["city"])
        self.assertEqual((s["group_by"], s["date"]["label"]), (["city"], "yesterday"))
        s = self.say(s, "change the date to today", date="today")
        self.assertEqual((s["date"]["from"], s["filters"]), ("2026-12-01", {"account manager": "alex"}))
        s = self.say(s, "show all-time calls")                       # even if the router says nothing
        self.assertIsNone(s["date"])
        s = self.say(s, "remove the name filter", remove=["account manager"])
        self.assertEqual(s["filters"], {})
        s = self.say(s, "start over", subject="calls")
        self.assertEqual((s["group_by"], s["date"]), ([], None))

    def test_what_overall_and_negated_days_mean(self):
        for message, want in [("give in overall", "all"), ("overall call report", "all"), ("i meant overall , dont take for today", "all"),
                              ("don't take only for today", "all"), ("not just today", "all"), ("overall calls today", "today"),
                              ("what is today's overall total", "today"), ("calls today, not yesterday", "today"),
                              ("not today, yesterday", "yesterday"), ("no, yesterday", "yesterday"), ("who has not called today", "today"),
                              ("overall calls in november", None), ("overall score of SE Record", None),
                              ("add the overall onboarding score", None)]:
            with self.subTest(message):
                self.assertEqual(conversation.date_in_message(message), want)

    def test_overall_changes_the_date_only(self):
        start = self.say(self.start(), "only alex", filters={"account manager": "alex"})
        s = self.say(start, "give in overall", remove=["group_by", "account manager"])
        self.assertEqual((s["date"], s["group_by"], s["filters"]),
                         (None, ["account manager"], {"account manager": "alex"}))
        s = self.say(start, "i meant overall , dont take for todayy", date="all")
        self.assertIsNone(s["date"])

    def test_filter_values_are_matched_to_stored_names(self):
        values = {"p.referral_type": [["Test_Agents1", 300], ["Event Organisers", 155], ["User", 90]]}
        with mock.patch.object(conversation.grounding, "_values", values):
            for typed in ("Event Organisers Dialled", "Event Organisers Call", "event organiser"):
                s = self.say(None, f"calls where referal type is {typed}", subject="calls", filters={"referal_type": typed})
                with self.subTest(typed):
                    self.assertEqual(s["filters"], {"referral type": "Event Organisers"})
                    self.assertEqual(conversation.unknown_values(s), [])
            stuck = {**self.start(), "filters": {"referral type": "Event Organisers Call"}}   # saved by an earlier turn
            self.assertEqual(self.say(stuck, "give in overall")["filters"], {"referral type": "Event Organisers"})
            s = self.say(None, "calls where referral type is Florists", subject="calls", filters={"referral type": "Florists"})
            self.assertIn("no referral type called \"Florists\"", conversation.unknown_values(s)[0])

    def test_dialled_is_not_a_filter_value(self):
        s = self.say(None, "overall dialled report", subject="calls", filters={"status": "Dialled"})
        self.assertEqual(s["filters"], {})
        stuck = {**self.start(), "filters": {"status": "Dialled"}}
        self.assertEqual(self.say(stuck, "give in overall")["filters"], {})
        s = self.say(self.start(), "only Call Back", filters={"status": "Call Back"})
        self.assertEqual(s["filters"], {"status": "Call Back"})

    def test_one_report_is_not_split_into_tables(self):
        reply = 'REPORT: {"subject": "calls", "group_by": ["account manager"], "date": "today"}'
        sql = "SELECT 1"
        with mock.patch.object(rag, "cloud_chat", return_value=reply), mock.patch.object(rag, "generate_sql", return_value=(sql, sql)), \
                mock.patch.object(rag, "retrieve", return_value=[]), mock.patch.object(auth, "run_sql", return_value=[{"n": 1}]), \
                mock.patch.object(rag, "write_answer", return_value="ok"), mock.patch.object(rag, "ask_sections") as split:
            rag.ask("get me a report of calls made today by account manager")
        split.assert_not_called()

    def test_date_words_win_even_with_typos(self):
        s = self.say(self.say(None, "calls today", subject="calls"), "i meant just for ystrdy")
        self.assertEqual(s["date"]["from"], "2026-11-30")

    def test_subject_status_and_undated_subjects(self):
        s = self.say(self.start(), "only Voicemail", filters={"status": "Voicemail"})
        s = self.say(s, "now quotes", subject="quotes")
        self.assertEqual(s["filters"], {})                           # a call outcome is not a quote status
        s = self.say(s, "how many records are there per contact status?", subject="organizations", group_by=["status"])
        self.assertEqual((s["date"], s["group_by"]), (None, ["status"]))

    def test_state_is_not_shared_or_changed_in_place(self):
        a = self.start()
        before = json.dumps(a)
        b = self.say(a, "only in Riverton", filters={"city": "Riverton"})
        self.assertEqual(json.dumps(a), before)
        self.assertNotEqual(a["filters"], b["filters"])
        self.assertEqual(self.say(None, "how many calls", subject="calls")["date"], None)

    def test_sql_must_apply_the_state(self):
        s = self.start()
        base = f"SELECT m.modified_by1, COUNT(*) AS n FROM `{MOD}` m WHERE m.modified_date = "
        ok = base + "'2026-11-30' GROUP BY m.modified_by1"
        conversation.check_sql(s, ok)
        conversation.check_sql(s, base + "DATE_SUB('2026-12-01', INTERVAL 1 DAY) GROUP BY 1")
        for bad in (base + "'2026-12-01' GROUP BY m.modified_by1", base + "'2026-11-30'",
                    f"SELECT m.modified_by1, COUNT(*) AS n FROM `{MOD}` m GROUP BY m.modified_by1"):
            with self.subTest(bad), self.assertRaises(sql_guard.SQLRejected):
                conversation.check_sql(s, bad)
        with self.assertRaises(sql_guard.SQLRejected):               # all dates asked, but a date is still there
            conversation.check_sql({**s, "date": None}, ok)
        loose = (f"SELECT m.modified_by1, COUNT(*) AS total, SUM(m.modified_date = '2026-11-30') AS n FROM `{MOD}` m "
                 "GROUP BY m.modified_by1")
        with self.assertRaises(sql_guard.SQLRejected):               # a total that ignores the date
            conversation.check_sql(s, loose)
        conversation.check_sql(s, loose.replace("COUNT(*) AS total, ", ""))
        with self.assertRaises(sql_guard.SQLRejected):               # a filter is missing
            conversation.check_sql({**s, "filters": {"city": "Riverton"}}, ok)

    def test_stored_per_conversation(self):
        old = storage.DB_PATH
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as d:
            storage.DB_PATH = os.path.join(d, "t.db")
            try:
                storage.init()
                a, b = storage.create_conversation("a")["id"], storage.create_conversation("b")["id"]
                storage.set_state(a, self.start())
                self.assertEqual(storage.get_state(a)["subject"], "calls")
                self.assertIsNone(storage.get_state(b))
                self.assertIsNone(storage.get_conversation(a, "b"))
            finally:
                storage.DB_PATH = old

    def test_unchanged_request_reruns_the_same_query(self):
        s = conversation.add_turn(self.start(), "q", "r", "SELECT 1", [])
        self.assertEqual(conversation.previous_sql(s, self.say(s, "account manager", group_by=["account manager"])), "SELECT 1")
        self.assertIsNone(conversation.previous_sql(s, self.say(s, "by city", group_by=["city"])))
        self.assertIsNone(conversation.previous_sql(s, self.say(s, "show the top 3", show="top 3")))
        self.assertIsNone(conversation.previous_sql(None, s))

    def test_which_replies_are_needless_questions(self):
        s = self.start()
        ask = conversation.needless_question
        self.assertTrue(ask("ASK", "Which field?", "quotes", s))
        self.assertTrue(ask("CHAT", "Would you like it by manager for yesterday?", "account manager", s))
        self.assertFalse(ask("CHAT", "How can I help?", "hi", s))
        self.assertFalse(ask("CHAT", "Yes. Want an example?", "can you connect to the quotes table?", s))
        self.assertFalse(ask("ASK", "Which data?", "show data", None))
        self.assertTrue(ask("CHAT", "Yesterday sam requested 2 quotes.", "i meant just for yesterday", s))
        self.assertFalse(ask("CHAT", "Dana had 37 calls.", "which of that was highest yesterday?", s))
        self.assertFalse(ask("CHAT", "You are welcome, 1 more thing?", "thanks, quotes can wait", s))

    def test_json_without_the_label_is_a_data_request(self):
        with mock.patch.object(rag, "cloud_chat", return_value='{"subject": "calls"}'):
            self.assertEqual(rag.route("calls", [], {})[0], "DATA")
        reply = 'CHAT: **Name filter removed.**\n\nDATA: {"remove": ["city"]}'
        with mock.patch.object(rag, "cloud_chat", return_value=reply):
            intent, text = rag.route("remove the city filter", [], {})
            self.assertEqual((intent, conversation.parse_changes(text)), ("DATA", {"remove": ["city"]}))
        with mock.patch.object(rag, "cloud_chat", return_value="Hello there"):
            self.assertEqual(rag.route("hi", [], {})[0], "CHAT")

    def test_a_reply_without_a_label_is_asked_again_once(self):
        for replies, expected in ((["You made 12 calls.", 'DATA: {"subject": "calls"}'], ("DATA", '{"subject": "calls"}')),
                                  (["Hello there", "Hi again"], ("CHAT", "Hi again")),
                                  (["Hello there", OSError("down")], ("CHAT", "Hello there"))):
            with self.subTest(replies), mock.patch.object(rag, "cloud_chat", side_effect=replies) as chat:
                self.assertEqual(rag.route("calls", [], {}), expected)
                self.assertEqual(chat.call_count, 2)

    def test_a_usable_reply_is_not_asked_again(self):
        for reply in ('{"subject": "calls"}', "CHAT: Hi", 'Sure. DATA: {"subject": "calls"}'):
            with self.subTest(reply), mock.patch.object(rag, "cloud_chat", return_value=reply) as chat:
                rag.route("calls", [], {})
                self.assertEqual(chat.call_count, 1)

    def test_data_label_after_a_sentence_is_still_a_lookup(self):
        for reply in ('Here are the organizations (list follows after lookup)\n\nDATA: {"subject": "organizations"}',
                      'CHAT: Sure. DATA: {"subject": "organizations"}', '**DATA:** {"subject": "organizations"}'):
            with self.subTest(reply), mock.patch.object(rag, "cloud_chat", return_value=reply):
                intent, text = rag.route("list organizations", [], {})
                self.assertEqual((intent, conversation.parse_changes(text)), ("DATA", {"subject": "organizations"}))

    def test_first_question_without_a_subject_word_takes_the_routers(self):
        self.assertEqual(self.say(None, "contact status report per city", subject="organizations")["subject"], "organizations")
        self.assertEqual(self.say(self.start(), "contact status report per city", subject="organizations")["subject"], "calls")

    def test_a_list_request_drops_the_old_grouping(self):
        report = self.say(None, "contact status report per city", subject="organizations", group_by=["city"],
                          metrics=["contact status report"], show="status columns")
        got = self.say(report, "List organizations in Lakeside with their website", subject="organizations",
                       metrics=["website"], filters={"city": "Lakeside"})
        self.assertEqual((got["group_by"], got["metrics"], got["show"], got["filters"]), ([], ["website"], "", {"city": "Lakeside"}))
        self.assertEqual(self.say(report, "which suppliers are in Lakeside", filters={"city": "Lakeside"})["group_by"], [])

    def test_grouping_stays_for_other_follow_ups(self):
        s = self.start()
        for message in ("what about yesterday?", "list calls by account manager", "show all-time calls", "now quote requests"):
            with self.subTest(message):
                self.assertEqual(self.say(s, message)["group_by"], ["account manager"])

    def test_pointing_at_the_last_result(self):
        s = conversation.add_turn(self.start(), "q", "r", "sql", [{"Account Manager": "dana@example.com", "Calls": 37}])
        got = self.say(s, "show only the top caller", filters={"account manager": "dana@example.com"})
        self.assertIn("dana", got["filters"]["account manager"])
        got = self.say(s, "quote requests", subject="quotes", filters={"account manager": "dana@example.com"})
        self.assertEqual(got["filters"], {})

    def test_no_clarification_when_there_is_context(self):
        replies = [("ASK", "Which field?"), ("ASK", "Which field again?")]
        with mock.patch.object(rag, "route", side_effect=replies) as route, mock.patch.object(rag, "retrieve", return_value=[]), \
                mock.patch.object(rag, "generate_sql", return_value=("SELECT 1", "")), \
                mock.patch.object(auth, "run_sql", return_value=[]), mock.patch.object(rag, "write_answer", return_value="ok"):
            out = rag.ask("now the quotes", state=self.start())
        self.assertEqual(out["intent"], "data")
        self.assertTrue(route.call_args.kwargs["no_ask"])
        self.assertNotIn("Which field", out["state"]["turns"][-1]["rewritten"])
        self.assertIn("Showing: calls", out["answer"])


MOD = "tabCall Status Partner Directory Mod Tracker"


class AmbiguousFields(unittest.TestCase):
    ASK = "Can you get me a list of general partners with project wise"

    def test_asks_which_project_is_meant(self):
        state, question, waiting = conversation.settle(None, self.ASK)
        self.assertIn("by \"project\" do you mean", question)
        self.assertEqual(waiting, {"term": "project", "question": self.ASK})

    def test_no_question_when_the_chat_has_settled_it(self):
        state, _, _ = conversation.settle({**conversation.new_state(), "choices": {"project": "own"}}, self.ASK)
        self.assertEqual(conversation.settle(state, self.ASK)[1:], (None, None))

    def test_no_question_for_other_words(self):
        self.assertEqual(conversation.settle(None, "how many calls today")[1:], (None, None))

    def test_the_users_words_can_settle_it(self):
        for message, choice in [("take it from the project feild not from the child table", "own"),
                                ("lead source EO owned Projects, project name", "own"),
                                ("quotes by project", "quotes")]:
            with self.subTest(message):
                state, question, _ = conversation.settle(None, message)
                self.assertIsNone(question)
                self.assertEqual(state["choices"]["project"], choice)

    def test_answering_1_or_2(self):
        self.assertEqual([conversation.pick_choice("project", m) for m in ("1", "2", "first", "Second one", "maybe")],
                         ["own", "quotes", "own", "quotes", None])

    def test_the_choice_reaches_the_sql_writer_and_the_checker(self):
        state = {**conversation.new_state(), "subject": "organizations", "metrics": ["project"], "choices": {"project": "own"}}
        self.assertIn("p.project", conversation.sql_instructions(state, "list projects"))
        self.assertIn("project from the company's own record", conversation.footer(state))
        bad = "SELECT c.site_name FROM `tabPartner Directory` p JOIN `tabQuote Record` c ON c.parent = p.name"
        with self.assertRaises(sql_guard.SQLRejected):
            conversation.check_sql(state, sql_guard.validate(bad))

    def test_ask_then_answer_runs_the_waiting_question(self):
        with mock.patch.object(rag, "route", return_value=("DATA", "{}")) as route:
            first = rag.ask(self.ASK)
            self.assertEqual(first["intent"], "ask")
            self.assertEqual(first["state"]["pending"]["question"], self.ASK)
            with mock.patch.object(rag, "generate_sql", return_value=("SELECT 1", "")),                     mock.patch.object(rag.auth, "run_sql", return_value=[{"Project": "x"}]),                     mock.patch.object(rag, "write_answer", return_value="ok"), mock.patch.object(rag, "retrieve", return_value=[]):
                second = rag.ask("the Project field on the company's own record", state=first["state"], choice="own")
        self.assertEqual(route.call_args.args[0], self.ASK)
        self.assertEqual(second["state"]["choices"], {"project": "own"})
        self.assertNotIn("pending", second["state"])


class ForgetTheLogic(unittest.TestCase):
    OLD = {**conversation.new_state(), "subject": "organizations", "choices": {"project": "own"},
           "filters": {"segment": "Event Organiser", "lead source": "EO owned Projects"}}

    def test_forget_and_new_condition_clear_the_old_filters(self):
        for message in ("forget the logic , i will give new condition", "new logic is here : lead source is X",
                        "ignore the previous conditions", "forget everything"):
            with self.subTest(message):
                s = conversation.merge(self.OLD, {}, message)
                self.assertEqual(s["filters"], {})
                self.assertEqual(s["choices"], {"project": "own"})

    def test_new_filters_after_forgetting_are_only_the_new_ones(self):
        s = conversation.merge(self.OLD, {"filters": {"lead source": "EO owned Projects", "referral type": "Event Organiser"}},
                               "new logic is here: lead source is EO Owned Projects referal type is Event Organiser")
        self.assertEqual(s["filters"], {"lead source": "EO owned Projects", "referral type": "Event Organisers"})

    def test_only_a_reset_waits_for_the_new_conditions(self):
        self.assertTrue(conversation.reset_only("forget the logic , i will give new condition"))
        self.assertTrue(conversation.reset_only("start over"))
        self.assertFalse(conversation.reset_only("new logic is here : lead source is EO Owned Projects"))
        self.assertFalse(conversation.reset_only("start over and show calls today"))
        with mock.patch.object(rag, "route") as route:
            out = rag.ask("forget the logic , i will give new condition", state=self.OLD)
        route.assert_not_called()
        self.assertEqual((out["intent"], out["state"]["filters"], out["state"]["choices"]), ("chat", {}, {"project": "own"}))

    def test_ordinary_messages_keep_the_filters(self):
        self.assertEqual(conversation.merge(self.OLD, {}, "and for last week?")["filters"], self.OLD["filters"])


class AddingAndNewReports(unittest.TestCase):
    OLD = {**conversation.new_state(), "subject": "organizations", "group_by": ["segment"], "choices": {"project": "own"},
           "filters": {"lead source": "EO owned Projects", "referral type": "Event Organisers"}}

    def test_also_add_keeps_the_grouping_that_is_there(self):
        s = conversation.merge(self.OLD, {"group_by": ["referred by"]}, "also add referred by in the report")
        self.assertEqual(s["group_by"], ["segment", "referred by"])

    def test_add_a_column_name_becomes_a_grouping_even_if_the_router_calls_it_layout(self):
        s = conversation.merge(self.OLD, {"show": ["referred by"]}, "add referred by in the report")
        self.assertEqual((s["group_by"], s["show"]), (["segment", "referred by"], ""))
        again = conversation.merge(s, {"group_by": ["segment"]}, "also add the type of main segment")
        self.assertEqual(again["group_by"], ["segment", "referred by"])

    def test_misspelled_referred_by_still_adds_the_grouping(self):
        for message in ("also add refered by feild in this", "add reffered by in this"):
            with self.subTest(message):
                self.assertEqual(conversation.merge(self.OLD, {}, message)["group_by"], ["segment", "referred by"])

    def test_diversified_points_to_the_status_pivot_rule(self):
        state = {**conversation.new_state(), "subject": "organizations"}
        self.assertIn("status pivot report", conversation.sql_instructions(state, "contact status for diversifed for each segment"))
        self.assertNotIn("status pivot report", conversation.sql_instructions(state, "count by segment"))

    def test_instead_replaces_the_grouping(self):
        s = conversation.merge(self.OLD, {"group_by": ["city"]}, "show by city instead")
        self.assertEqual(s["group_by"], ["city"])

    def test_a_new_report_starts_without_the_old_filters(self):
        s = conversation.merge(self.OLD, {"filters": {"referred by": "robin"}, "group_by": ["segment"]},
                               "get a report of referred by robin, type of main segment, count of total leads")
        self.assertEqual(list(s["filters"]), ["referred by"])
        self.assertEqual(s["choices"], {"project": "own"})

    def test_follow_ups_that_mention_the_report_keep_the_filters(self):
        for message in ("add referred by in the report", "show the report for last week", "can you give me the report again"):
            with self.subTest(message):
                self.assertEqual(conversation.merge(self.OLD, {}, message)["filters"], self.OLD["filters"])


class AddFieldSearch(unittest.TestCase):
    def test_finds_fields_even_with_typos_and_other_words(self):
        for typed, label in [("refered by", "Referred By"), ("reffered", "Referred By"), ("lead sorce", "Lead Source"),
                             ("phone", "Contact 1 Mobile Number"), ("list price", "List Price"), ("contact stat", "Contact Status")]:
            with self.subTest(typed):
                self.assertIn(label, [f["label"] for f in fields.search(typed, 8)])

    def test_nothing_typed_gives_the_usual_fields_and_nonsense_gives_none(self):
        self.assertIn("Referred By", [f["label"] for f in fields.search("")])
        self.assertEqual(fields.search("zzzzzz"), [])

    def test_each_field_says_where_it_is_and_how_it_is_added(self):
        by = {f["id"]: f for f in fields.catalog()}
        self.assertEqual(by[f"{config.TABLE}.referred_by"]["kind"], "group")
        self.assertEqual(by["tabProject.list_price"]["where"], fields.WHERE["tabProject"])
        self.assertNotIn(f"{config.TABLE}.project", by)   # the Project ID itself is not offered; its details are


class AuditFixes(unittest.TestCase):
    def test_summary_figures_cover_all_rows(self):
        rows = [{"Name": f"org {i}", "Phone": "123", "Received": 1, "Win %": 50} for i in range(615)]
        rows[600]["Received"] = 25   # beyond the sample the AI sees
        with mock.patch.object(rag, "cloud_chat", return_value="ok") as chat:
            rag.write_answer("catering list, all dates", rows)
        prompt = chat.call_args.args[0][1]["content"]
        self.assertIn("number of rows: 615; Received: total 639, highest 25 (org 600).", prompt)
        self.assertIn("Do not work out percentages", prompt)
        self.assertNotIn("Win %: total", prompt)

    def test_only_numbers_that_mean_tables_are_counted(self):
        for text, count in [("5 different reports for 5 main segments", 5), ("separate table for three segments", 3),
                            ("one table per city for the last 7 days", None), ("separate tables per city for 2026", None),
                            ("a separate report per segment with the top 3 companies in each", None),
                            ("separate tables for Catering, Printing and SECURITY", None), ("contact 1 phone, separate tables", None), ("3 different report for Catering, SECURITY", 3)]:
            with self.subTest(text):
                self.assertEqual(rag._section_count(text), count)

    def test_singular_separate_table_is_understood(self):
        self.assertTrue(rag.wants_sections("separate table for Catering, Printing and SECURITY"))
        self.assertFalse(rag.wants_sections("a different report for last week"))
        self.assertFalse(rag.wants_sections("top 5 segments in one table"))

    def test_three_named_segments_give_three_filled_tables(self):
        segments = [["Security Systems", 1996], ["Catering", 615], ["Indoor Lighting", 253], ["Outdoor Lighting", 207], ["SECURITY", 37]]
        template = (f"SELECT p.company_name FROM `{M}` p WHERE p.type_of_main_segment1 IN ('Catering', 'SECURITY', 'Outdoor Lighting') "
                    "AND p.type_of_main_segment1 = '__SPLIT__'")
        ran = []

        def run(sql, erp=None):
            ran.append(sql)
            return [{"v": "Catering", "n": 1}] if " AS `n`" in sql or " AS n" in sql else [{"company_name": "Secret Co"}]

        request = "3 different report for the Catering , SECURITY , Outdoor Lighting"
        with mock.patch.object(rag.grounding, "_values", {"p.type_of_main_segment1": segments}), \
                mock.patch.object(rag, "retrieve", return_value=[]), mock.patch.object(rag.auth, "run_sql", run), \
                mock.patch.object(rag, "generate_sql", return_value=(sql_guard.validate(template), "")), \
                mock.patch.object(rag, "cloud_chat", return_value="ok") as chat:
            out = rag.ask_sections(request, request, [])
        self.assertEqual([s["title"] for s in out["sections"]], ["Catering", "Security Systems", "Outdoor Lighting"])
        self.assertTrue(all(" IN (" not in q for q in ran[1:]), ran[1:])
        self.assertIn("Security Systems", " ".join(ran[1:]))
        self.assertNotIn("Secret Co", chat.call_args.args[0][1]["content"].split("Request:")[1].split("highest")[0])

    def test_plural_names_are_not_added_up(self):
        for name in ("Years", "Rates", "Averages"):
            self.assertTrue(rag._NOT_ADDITIVE.search(name), name)

    def test_exists_follows_the_table_and_column_rules(self):
        query = f"SELECT p.name FROM `{M}` p WHERE NOT EXISTS (SELECT 1 FROM {{}} x WHERE x.{{}} = p.name)"
        sql_guard.validate(query.format("`tabQuote Record`", "parent"))
        for table, column in (("`tabUser`", "name"), ("`tabQuote Record`", "password")):
            with self.subTest(table), self.assertRaises(sql_guard.SQLRejected):
                sql_guard.validate(query.format(table, column))


class WhichName(unittest.TestCase):
    VALUES = {"p.type_of_main_segment1": [["Security Systems", 1996], ["Catering", 615], ["SECURITY", 37]],
              "p.account_manager": [["harold@x.com", 5], ["harper@x.com", 3], ["alex@x.com", 2]]}

    def run_ask(self, question, router, state=None, choice=None, orgs=()):
        with mock.patch.object(rag.grounding, "_values", self.VALUES), mock.patch.object(rag, "route", return_value=("DATA", router)), \
                mock.patch.object(rag, "_run", side_effect=lambda new, *a: {"state": new, "intent": "data"}), \
                mock.patch.object(rag.auth, "run_sql", return_value=[{"v": v, "n": 1} for v in orgs]):
            return rag.ask(question, state=state, choice=choice)

    def test_security_is_asked_and_the_pick_is_remembered(self):
        first = self.run_ask("list SECURITY organizations", '{"subject": "organizations", "filters": {"segment": "SECURITY"}}')
        self.assertEqual(first["intent"], "ask")
        self.assertEqual([o["label"] for o in first["options"]], ["Security Systems", "SECURITY", "All of these"])
        for reply, choice, expected in (("SECURITY", "2", "SECURITY"), ("1", None, "Security Systems"),
                                        ("All of these", "3", "Security Systems, SECURITY")):
            with self.subTest(reply):
                done = self.run_ask(reply, "{}", state=json.loads(json.dumps(first["state"])), choice=choice)
                self.assertEqual(done["state"]["filters"]["segment"], expected)
                self.assertNotIn("pending", done["state"])
        again = self.run_ask("only SECURITY organizations", '{"filters": {"segment": "SECURITY"}}', state=done["state"])
        self.assertEqual(again["intent"], "data")

    def test_manager_and_organization_are_asked_too(self):
        out = self.run_ask("leads of account manager har", '{"subject": "organizations", "filters": {"account manager": "har"}}')
        self.assertEqual([o["label"] for o in out["options"]][:2], ["harold@x.com", "harper@x.com"])
        out = self.run_ask("show organization Apex", '{"subject": "organizations", "filters": {"organization name": "Apex"}}',
                           orgs=["Apex Catering", "Apex Cleaning, LLC"])
        self.assertEqual(out["intent"], "ask")
        out = self.run_ask("leads of alex", '{"subject": "organizations", "filters": {"account manager": "alex"}}')
        self.assertEqual(out["intent"], "data")

    def test_a_picked_name_must_be_matched_exactly(self):
        state = {**conversation.new_state(), "subject": "organizations", "filters": {"segment": "SECURITY"},
                 "picked": {"segment": {"security": ["SECURITY"]}}}
        query = f"SELECT p.company_name FROM `{M}` p WHERE p.type_of_main_segment1 {{}}"
        with self.assertRaises(sql_guard.SQLRejected):
            conversation.check_sql(state, sql_guard.validate(query.format("LIKE '%SECURITY%'")))
        conversation.check_sql(state, sql_guard.validate(query.format("= 'SECURITY'")))
        self.assertIn("exactly 'SECURITY'", conversation.sql_instructions(state, "list them"))


@unittest.skipUnless(shutil.which("node"), "node is needed to run the page's code")
class ExcelSheets(unittest.TestCase):
    def test_each_table_is_its_own_sheet(self):
        js = pathlib.Path(__file__).parent.parent.joinpath("webpage", "chatbot.js").read_text(encoding="utf8")
        code = js[js.index("  // ---------- Excel file"):js.index("  // ---------- end Excel")]
        esc = js[js.index("  function esc("):js.index("  function api(")]
        label = js[js.index("  function label("):js.index("  function cell(")]
        long = "Outdoor Lighting / Slider and Stage Lighting"
        sections = [{"title": "Catering", "rows": [{"company_name": "=1+1 <A&B>\u0001", "total": 5}]},
                    {"title": long, "rows": []}, {"title": long, "rows": []}]
        script = esc + label + code + "process.stdout.write(Buffer.concat(xlsx(" + json.dumps(sections) + ")))"
        out = subprocess.run(["node", "-"], input=script.encode(), capture_output=True, check=True).stdout
        book = openpyxl.load_workbook(io.BytesIO(out))
        self.assertEqual(book.sheetnames[0], "Catering")
        self.assertEqual(len({n.lower() for n in book.sheetnames}), 3)
        self.assertTrue(all(len(n) <= 31 for n in book.sheetnames))
        cells = list(book["Catering"].iter_rows())
        self.assertEqual([c.value for c in cells[0]], ["Company Name", "total"])
        self.assertEqual((cells[1][0].value, cells[1][0].data_type, cells[1][1].value), ("=1+1 <A&B>", "s", 5))


@unittest.skipUnless(shutil.which("node"), "node is needed to run the page's code")
class ReportFilters(unittest.TestCase):
    def test_a_filtered_report_adds_its_total_up_again(self):
        js = pathlib.Path(__file__).parent.parent.joinpath("webpage", "chatbot.js").read_text(encoding="utf8")
        code = js[js.index("  // ---------- report filters"):js.index("  // ---------- end filters")]
        rows = [{"name": "a", "calls": 2, "share %": 40, "city": "X"}, {"name": "b", "calls": 3, "share %": 60, "city": None},
                {"name": "Grand Total", "calls": 5, "share %": None, "city": None}]
        script = code + ("var r = " + json.dumps(rows) + ";process.stdout.write(JSON.stringify(["
                         "filterRows(r, {name: {b: true}}, null), filterRows(r, {}, {col: 'city', dir: -1}),"
                         "filterRows(r, {city: {'': true}}, null).length, filterRows(r, {name: {zz: true}}, null)]))")
        out = subprocess.run(["node", "-"], input=script.encode(), capture_output=True, check=True).stdout
        one, ordered, blanks, none = json.loads(out)
        self.assertEqual(one, [rows[1], {"name": "Grand Total", "calls": 3, "share %": None, "city": None}])
        self.assertEqual([r["name"] for r in ordered], ["a", "b", "Grand Total"])   # blanks last, the total stays last
        self.assertEqual((blanks, none), (2, []))


class SiteNames(unittest.TestCase):
    JOIN = f"FROM `{M}` p JOIN `{QUOTE}` c ON c.parent = p.name AND c.parentfield = 'quote'"

    def test_a_project_id_is_never_shown_as_the_name(self):
        raw = sql_guard.validate(f"SELECT p.company_name, c.site_name, COUNT(*) {self.JOIN} GROUP BY 1, 2")
        with self.assertRaisesRegex(sql_guard.SQLRejected, "project's ID"):
            rag.check_business_rules("most quotes by site", raw)
        rag.check_business_rules("quotes with the project id", raw)
        with self.assertRaises(sql_guard.SQLRejected):
            rag.check_business_rules("site names instead of the project ids", raw)
        rag.check_business_rules("how many properties", sql_guard.validate(f"SELECT COUNT(DISTINCT c.site_name) {self.JOIN}"))
        rag.check_business_rules("most quotes by site", sql_guard.validate(
            f"SELECT pr.project_name, COUNT(*) {self.JOIN} JOIN `tabProject` pr ON pr.name = c.site_name GROUP BY 1"))

    def test_asking_for_the_name_keeps_the_report(self):
        state = {**conversation.new_state(), "subject": "quotes", "metrics": ["quotes"],
                 "group_by": ["partner name", "site name"], "show": "top 5",
                 "turns": [{"sql": f"SELECT c.site_name, COUNT(*) {self.JOIN} GROUP BY 1 LIMIT 5", "result": ""}]}
        router = {"subject": "properties", "metrics": ["properties"]}
        for message in ("i need the site name", "Show project names instead of the IDs"):
            new = conversation.merge(state, router, message)
            self.assertEqual((new["subject"], new["metrics"], new["group_by"]), ("quotes", ["quotes"], state["group_by"]), message)
            self.assertIn("top 5", new["show"])
            self.assertIn("LIMIT 5", new["show"])
        with mock.patch.object(rag, "route") as router_call, mock.patch.object(rag, "_run", return_value="report") as run:
            self.assertEqual(rag.ask("i need the site name", state=state), "report")
        router_call.assert_not_called()
        self.assertEqual(run.call_args.args[0]["metrics"], ["quotes"])
        self.assertIsNone(conversation.same_report_with_names(state, "list all site names in Lakeside"))
        self.assertIsNone(conversation.same_report_with_names(conversation.new_state(), "i need the site name"))


class StressTestFixes(unittest.TestCase):
    """Faults found by tests/results/stress: filters and groupings forgotten, or the wrong column used."""

    def say(self, state, message, **changes):
        return conversation.merge(state, changes, message)

    def test_spelled_out_filters_are_remembered_without_the_router(self):
        s = self.say(None, "count of leads by city, only lead source Google, only qualified no", subject="organizations")
        self.assertEqual(s["filters"], {"qualified": "No", "lead source": "Google"})
        s = self.say(s, "also include lead source Website")
        self.assertEqual(s["filters"]["lead source"], "Google, Website")
        s = self.say(s, "only qualified no", filters={"qualified": "yes"})
        self.assertEqual(s["filters"]["qualified"], "No")
        s = self.say(None, "count of quotes by segment, only received quotes", subject="quotes")
        s = self.say(s, "add selected quotes too")
        self.assertEqual(s["filters"]["status"], "Received, Selected")

    def test_qualified_as_a_column_is_not_a_filter(self):
        for message in ("count of leads by qualified and lead source", "count of leads by city and qualified"):
            s = self.say(None, message, subject="organizations", filters={"qualified": "yes"})
            self.assertNotIn("qualified", s["filters"], message)
        s = self.say(s, "add qualified to the report", filters={"qualified": "yes"})
        self.assertNotIn("qualified", s["filters"])

    def test_by_qualified_and_lead_source_is_not_qualified_leads(self):
        s = self.say(None, "count of leads by qualified and lead source", subject="organizations")
        self.assertEqual((s["filters"], s["group_by"]), ({}, ["qualified", "lead source"]))
        state = {**conversation.new_state(), "subject": "quotes", "filters": {"status": "Selected"}}
        with self.assertRaises(sql_guard.SQLRejected):
            conversation.check_sql(state, "SELECT COUNT(*) FROM `tabPartner Directory` p WHERE p.contact_status = 'Selected'")

    def test_contact_status_of_an_earlier_report_does_not_carry_over(self):
        first = self.say(None, "count of leads by city, only contact status Discussed", subject="organizations")
        first = conversation.add_turn(first, "only contact status Discussed", "q", "SELECT 1", [])
        second = self.say(first, "count of calls by city this month, only Voicemail calls", subject="calls")
        self.assertTrue(conversation.uses_company_status(second, "only Voicemail calls"))
        asked = self.say(None, "count of calls by contact status", subject="calls")
        self.assertFalse(conversation.uses_company_status(asked, "make it last month"))

    def test_qualified_yes_or_no_is_two_columns(self):
        for router in ({"group_by": ["qualified"], "filters": {"segment": "Printing"}}, {"filters": {"segment": "Printing", "qualified": "yes"}}):
            s = self.say(None, "report where type of main segment is printing and qualified yes or no count", subject="organizations", **router)
            self.assertEqual((s["group_by"], s["filters"].get("qualified")), (["segment"], None), router)
            self.assertIn(conversation.QUALIFIED_COLUMNS, s["show"])
        # still there when the user only edits the report
        edited = conversation.apply_edit(s, {"group_by": [], "fields": [], "filters": ["segment"]})
        self.assertIn("as columns", conversation.sql_instructions(edited, "Edited the report"))

    def test_a_status_is_not_also_a_filter_of_its_own(self):
        s = self.say(None, "count of quotes by segment, only requested quotes", subject="quotes", filters={"requested": "yes"})
        self.assertEqual(s["filters"], {"status": "Requested"})

    def test_the_no_in_a_value_removes_nothing(self):
        s = self.say(None, "count of calls by city this year, only Cleaning segment, only No Response calls", subject="calls")
        self.assertEqual(s["filters"], {"segment": "Cleaning", "status": "No Response"})
        s = self.say(None, "count of leads by city, only Riverton, only qualified no", subject="organizations")
        self.assertEqual(s["filters"], {"city": "Riverton", "qualified": "No"})
        s = self.say(s, "now exclude contact status Discussed")
        self.assertEqual(s["filters"]["status"], "not Discussed")
        s = self.say(s, "add qualified to the report")
        self.assertEqual(s["group_by"], ["city", "qualified"])

    def test_every_value_of_a_filter_is_in_the_query(self):
        state = {**conversation.new_state(), "filters": {"segment": "Security Systems, Cleaning"}}
        with self.assertRaises(sql_guard.SQLRejected):
            conversation.check_sql(state, "SELECT COUNT(*) FROM `tabPartner Directory` p WHERE p.type_of_main_segment1 = 'Cleaning'")

    def test_status_columns_keep_the_total(self):
        state = {**conversation.new_state(), "show": conversation.STATUS_COLUMNS}
        sql = "SELECT p.city, {}SUM(p.contact_status = 'Discussed') AS `Discussed` FROM `tabPartner Directory` p GROUP BY p.city"
        with self.assertRaises(sql_guard.SQLRejected):
            conversation.check_sql(state, sql.format(""))
        conversation.check_sql(state, sql.format("COUNT(*) AS `Total`, "))

    def test_groupings_come_from_the_words(self):
        s = self.say(None, "count of calls by segment and outcome this month", subject="calls")
        self.assertEqual(s["group_by"], ["segment", "status"])
        s = self.say(s, "remove the segment grouping", group_by=["segment"])
        self.assertEqual(s["group_by"], ["status"])
        s = self.say({**conversation.new_state(), "subject": "organizations", "group_by": ["city"]},
                     "also include Cleaning segment", group_by=["segment"])
        self.assertEqual(s["group_by"], ["city"])

    def test_a_different_report_starts_clean(self):
        first = self.say(None, "count of calls by city last week, only Lakeside", subject="calls")
        for message in ("now give me a different report: count of quotes by segment", "forget that, I want a new report: count of quotes by segment",
                        "start a new report, count of quotes by segment", "now I want count of quotes by segment", "count of quotes by segment"):
            s = self.say(first, message, subject="quotes")
            self.assertEqual((s["filters"], s["date"], s["group_by"]), ({}, None, ["segment"]), message)
        self.assertEqual(self.say(first, "count of those calls by segment too")["filters"], {"city": "Lakeside"})

    def test_a_call_outcome_is_not_the_company_status(self):
        state = {**conversation.new_state(), "subject": "calls", "filters": {"status": "Discussed"}}
        sql = ("SELECT COUNT(*) FROM `tabPartner Directory` p JOIN `tabCall Status Partner Directory Mod Tracker` m "
               "ON m.parent = p.name WHERE {} = 'Discussed'")
        with self.assertRaises(sql_guard.SQLRejected):
            conversation.check_sql(state, sql.format("p.contact_status"), message="only Discussed calls")
        conversation.check_sql(state, sql.format("m.new_value"), message="only Discussed calls")
        conversation.check_sql(state, sql.format("p.contact_status"), message="calls to leads with contact status Discussed")

    def test_a_list_of_project_ids_is_refused(self):
        with self.assertRaises(sql_guard.SQLRejected):
            rag.check_business_rules("quotes by status", "SELECT c.status, GROUP_CONCAT(DISTINCT c.site_name) FROM `tabQuote Record` c GROUP BY 1")


class EditSeparateTables(unittest.TestCase):
    TEMPLATE = f"SELECT p.company_name, p.city FROM `{M}` p WHERE p.type_of_main_segment1 = '__SPLIT__'"

    def test_a_weakened_or_moved_placeholder_is_written_again(self):
        bad = [f"SELECT p.company_name FROM `{M}` p WHERE p.type_of_main_segment1 IN ('Catering') AND (p.name = '__SPLIT__' OR TRUE)",
               f"SELECT p.company_name FROM `{M}` p WHERE p.name = '__SPLIT__'", self.TEMPLATE]
        with mock.patch.object(rag, "sql_llm", side_effect=bad) as model:
            sql, _ = rag.generate_sql("x", [], require=rag.SPLIT, split_on="type_of_main_segment1")
        self.assertEqual((model.call_count, rag._split_column(sql).name), (3, "type_of_main_segment1"))

    def test_the_placeholder_counts_as_the_filter_it_splits(self):
        state = {**conversation.new_state(), "subject": "organizations", "filters": {"segment": "Catering, SECURITY", "city": "Greenfield"}}
        conversation.check_sql(state, sql_guard.validate(self.TEMPLATE + " AND p.city LIKE '%Greenfield%'"), grouping=False)
        with self.assertRaises(sql_guard.SQLRejected):   # other filters are still required
            conversation.check_sql(state, sql_guard.validate(self.TEMPLATE), grouping=False)

    def test_an_edit_keeps_the_same_tables_and_arranges_each(self):
        def run(sql, erp=None):
            return [{"v": "Catering", "n": 9}] if " AS `n`" in sql else [{"company_name": "A", "city": "Greenfield"}]

        with mock.patch.object(rag, "retrieve", return_value=[]), mock.patch.object(rag.auth, "run_sql", run), \
                mock.patch.object(rag, "cloud_chat", return_value="ok"), \
                mock.patch.object(rag, "generate_sql", return_value=(sql_guard.validate(self.TEMPLATE), "")) as write:
            start = {**conversation.new_state(), "subject": "organizations"}
            first = rag._run(start, "separate tables for Catering and SECURITY", "DATA", [], None, None, tables=["Catering", "SECURITY"])
            state = first["state"]
            self.assertEqual((state["sections"], state["columns"]), (["Catering", "SECURITY"], ["company_name", "city"]))
            self.assertEqual(conversation.report_view(state)["columns"], ["company_name", "city"])
            write.reset_mock()
            out = rag.ask("Edit report", state=state, edit={"group_by": [], "fields": [], "filters": [], "columns": ["company_name"], "sort": []})
        write.assert_not_called()   # only the layout changed: the same query
        self.assertEqual([s["title"] for s in out["sections"]], ["Catering", "SECURITY"])
        self.assertEqual([list(s["rows"][0]) for s in out["sections"]], [["company_name"], ["company_name"]])


class EditReport(unittest.TestCase):
    OLD = {**conversation.new_state(), "subject": "organizations", "group_by": ["segment"], "filters": {"referred by": "Robin"},
           "date": conversation.resolve_date("today")}
    REF = f"{config.TABLE}.referred_by"

    def test_remove_and_add(self):
        s = conversation.apply_edit(self.OLD, {"group_by": [], "fields": [self.REF, "tabProject.list_price"], "filters": [], "keep_date": False})
        self.assertEqual((s["group_by"], s["filters"], s["date"]), ([], {}, None))
        self.assertEqual([(f["column"], f["kind"]) for f in s["fields"]], [("referred_by", "group"), ("list_price", "detail")])
        self.assertEqual(s["choices"]["project"], "own")   # a Project field comes from the company's own Project

    def test_the_page_can_only_keep_or_pick_from_the_catalog(self):
        s = conversation.apply_edit(self.OLD, {"group_by": ["segment", "made up"], "fields": ["tabX.evil", "'; DROP"], "filters": ["referred by", "x"]})
        self.assertEqual((s["group_by"], list(s["filters"]), s["fields"]), (["segment"], ["referred by"], []))

    def test_a_field_already_grouped_by_is_not_added_twice(self):
        s = conversation.apply_edit(self.OLD, {"group_by": ["segment"], "fields": [f"{config.TABLE}.type_of_main_segment1", self.REF]})
        self.assertEqual([f["column"] for f in s["fields"]], ["referred_by"])

    def test_the_report_is_written_from_the_picked_fields(self):
        s = conversation.apply_edit(self.OLD, {"group_by": ["segment"], "fields": [self.REF, f"{config.TABLE}.contact_1_mobile_number"],
                                               "filters": []})
        self.assertIn("grouped by segment and referred by", conversation.render(s))
        self.assertIn("with the columns Contact 1 Mobile Number", conversation.render(s))
        self.assertIn("by segment, Referred By", conversation.footer(s))
        self.assertIn(f"p.referred_by ('Referred By')", conversation.sql_instructions(s, "x"))
        self.assertEqual(conversation.report_view(s)["fields"][0]["label"], "Referred By")
        self.assertIn("grouped by segment, Referred By", conversation.edit_summary(s))

    def test_the_query_must_use_the_picked_columns(self):
        s = conversation.apply_edit(self.OLD, {"group_by": [], "fields": [self.REF], "filters": [], "keep_date": False})
        good = sql_guard.validate(f"SELECT p.referred_by AS r, COUNT(*) AS n FROM `{config.TABLE}` p GROUP BY p.referred_by")
        conversation.check_sql(s, good)
        for bad in (f"SELECT p.city AS r, COUNT(*) AS n FROM `{config.TABLE}` p GROUP BY p.city",
                    f"SELECT p.referred_by AS r, COUNT(*) AS n FROM `{config.TABLE}` p GROUP BY p.city"):
            with self.subTest(bad), self.assertRaises(sql_guard.SQLRejected):
                conversation.check_sql(s, sql_guard.validate(bad))

    def test_ask_with_an_edit_writes_the_query_again_without_the_router(self):
        with mock.patch.object(rag, "route") as route, mock.patch.object(rag, "generate_sql", return_value=("SELECT 1", "")) as gen, \
                mock.patch.object(rag.auth, "run_sql", return_value=[{"r": "x"}]), mock.patch.object(rag, "write_answer", return_value="ok"), \
                mock.patch.object(rag, "retrieve", return_value=[]):
            out = rag.ask("Edit report", state=self.OLD, edit={"group_by": ["segment"], "fields": [self.REF], "filters": ["referred by"]})
        route.assert_not_called()
        self.assertEqual(gen.call_args.kwargs["state"]["fields"][0]["column"], "referred_by")
        self.assertTrue(out["question"].startswith("Edited the report"))
        self.assertEqual(out["state"]["fields"][0]["column"], "referred_by")


class ValuesAsColumns(unittest.TestCase):
    def test_zero_value_columns_are_dropped_and_names_kept(self):
        rows = [{"Segment": "A", "Total Orgs": 5, "Qualified / No": 2, "Qualified / Yes": 3, "Quote Status / Received": 4, "Quote Status / Revised - V5": 0},
                {"Segment": "B", "Total Orgs": 1, "Qualified / No": 1, "Qualified / Yes": 0, "Quote Status / Received": 0, "Quote Status / Revised - V5": 0}]
        out, pivot = rag.to_pivot(rows)
        self.assertTrue(pivot)
        self.assertEqual(list(out[0]), ["Segment", "Grand Total", "Qualified / No", "Qualified / Yes", "Quote Status / Received"])
        self.assertEqual(out[-1]["Grand Total"], 6)

    def test_the_rule_is_given_only_when_values_are_asked_as_columns(self):
        state = conversation.new_state()
        self.assertIn("VALUES AS COLUMNS", conversation.sql_instructions(state, "segment, qualified yes or no, quote status all the values"))
        self.assertNotIn("VALUES AS COLUMNS", conversation.sql_instructions(state, "how many leads in Lakeside"))

    def test_just_get_me_a_report_starts_fresh(self):
        self.assertTrue(conversation._FRESH_REPORT.search("just get me a report of type of main segment"))


class AdvancedReportFixes(unittest.TestCase):
    """Problems found by running 50 advanced reports against the chatbot."""
    def merge(self, message, changes, state=None):
        return conversation.merge(state or conversation.new_state(), changes, message)

    def test_a_status_filter_must_be_a_real_status(self):
        s = self.merge("how many leads have never been called", {"subject": "organizations", "metrics": ["leads"], "filters": {"status": "Never"}})
        self.assertNotIn("status", s["filters"])
        s = self.merge("organizations with a received quote", {"subject": "organizations", "filters": {"status": "Received"}})
        self.assertNotIn("status", s["filters"])
        s = self.merge("how many are Discussed", {"subject": "organizations", "filters": {"status": "Discussed"}})
        self.assertEqual(s["filters"]["status"], "Discussed")

    def test_declined_quotes_means_declined_to_quote(self):
        s = self.merge("declined reason wise count of declined quotes", {"subject": "quotes", "filters": {"status": "Declined"}})
        self.assertEqual(s["filters"]["status"], "Declined to quote")

    def test_also_adds_a_metric_instead_of_replacing_the_report(self):
        base = self.merge("calls per account manager this week", {"subject": "calls", "metrics": ["calls"], "group_by": ["account manager"]})
        s = self.merge("now show quotes requested too", {"subject": "quotes", "metrics": ["quotes requested"]}, base)
        self.assertEqual(s["subject"], "calls")
        self.assertEqual(s["metrics"], ["calls", "quotes requested"])
        s = self.merge("now show quotes requested instead", {"subject": "quotes", "metrics": ["quotes requested"]}, base)
        self.assertEqual(s["subject"], "quotes")

    def test_diversified_is_not_a_grouping_by_status(self):
        s = self.merge("city wise contact status diversified", {"subject": "organizations", "group_by": ["city", "status"]})
        self.assertEqual(s["group_by"], ["city"])

    def test_referred_by_a_person_is_not_a_lead_source(self):
        s = self.merge("segment wise leads referred by robin casey", {"subject": "organizations", "group_by": ["segment"], "filters": {"lead source": "Robin Casey"}})
        self.assertNotIn("lead source", s["filters"])
        self.assertIn("referred by", s["filters"])

    def test_own_date_condition_is_allowed_when_all_dates(self):
        state = conversation.new_state()
        sql = "SELECT COUNT(*) FROM `tabPartner Directory` p WHERE p.last_called_date < '2026-11-04'"
        with self.assertRaises(sql_guard.SQLRejected):
            conversation.check_sql(state, sql, message="how many leads were called")
        conversation.check_sql(state, sql, message="leads whose last called date is older than 30 days")

    def test_asked_for_selected_quotes_or_qualified_must_be_in_the_query(self):
        state = conversation.new_state()
        with self.assertRaises(sql_guard.SQLRejected):
            conversation.check_sql(state, "SELECT AVG(c.price_quote) FROM `tabQuote Record` c", message="average price of selected quotes")
        conversation.check_sql(state, "SELECT AVG(c.price_quote) FROM `tabQuote Record` c WHERE c.status = 'Selected'", message="average price of selected quotes")
        with self.assertRaises(sql_guard.SQLRejected):
            conversation.check_sql(state, "SELECT p.company_name FROM `tabPartner Directory` p WHERE p.city = 'Lakeside'", message="list qualified leads in Lakeside")
        conversation.check_sql(state, "SELECT p.company_name FROM `tabPartner Directory` p WHERE p.qualified = 'Yes'", message="list qualified leads")
        conversation.check_sql(state, "SELECT COUNT(*) FROM `tabPartner Directory` p WHERE p.qualified = 'No'", message="not qualified leads")


    def test_x_wise_is_not_a_filter_value_and_a_date_is_not_a_filter(self):
        s = self.merge("account manager wise number of leads", {"subject": "organizations", "group_by": ["account manager"],
                                                                      "filters": {"account manager": "wise", "date": "older than 30 days"}})
        self.assertEqual(s["filters"], {})

    def test_grouping_is_read_from_the_words_when_the_router_gives_none(self):
        s = self.merge("count of leads by type of main segment", {"subject": "organizations", "metrics": ["count"]})
        self.assertEqual(s["group_by"], ["segment"])
        s2 = self.merge("add qualified yes and no columns", {"metrics": ["qualified yes"]}, s)
        self.assertEqual(s2["group_by"], ["segment"])
        self.assertEqual(conversation._grouped_by("leads for each city and segment wise"), ["city", "segment"])
        self.assertEqual(conversation._grouped_by("how many leads are there"), [])

    def test_main_status_column_and_site_name_are_checked(self):
        state = conversation.new_state()
        with self.assertRaises(sql_guard.SQLRejected):
            conversation.check_sql(state, "SELECT COUNT(*) FROM `tabPartner Directory` p WHERE p.status = 'Discussed'", message="discussed leads")
        conversation.check_sql(state, "SELECT COUNT(*) FROM `tabPartner Directory` p WHERE p.contact_status = 'Discussed'", message="discussed leads")
        with self.assertRaises(sql_guard.SQLRejected):
            conversation.check_sql(state, "SELECT p.company_name, COUNT(*) FROM `tabPartner Directory` p GROUP BY 1", message="top 10 site names by quotes")

    def test_month_wise_and_site_name_instructions(self):
        state = conversation.new_state()
        self.assertIn("MONTH WISE", conversation.sql_instructions(state, "month wise quotes received"))
        self.assertNotIn("MONTH WISE", conversation.sql_instructions(state, "quotes received"))
        self.assertIn("SITE NAME", conversation.sql_instructions(state, "top site names"))

    def test_excluded_values_must_be_left_out_not_selected(self):
        state = {**conversation.new_state(), "filters": {"referral type": "Test_Agents1"}}
        msg = "lead source wise count of leads excluding referral type Test_Agents1"
        self.assertEqual(conversation.excluded_filters(state, msg), [("referral type", "Test_Agents1")])
        self.assertEqual(conversation.excluded_filters(state, "leads with referral type Test_Agents1"), [])
        bad = "SELECT p.lead_source, COUNT(*) FROM `tabPartner Directory` p WHERE p.referral_type = 'Test_Agents1' GROUP BY 1"
        good = "SELECT p.lead_source, COUNT(*) FROM `tabPartner Directory` p WHERE p.referral_type IS NULL OR p.referral_type <> 'Test_Agents1' GROUP BY 1"
        with self.assertRaises(sql_guard.SQLRejected):
            conversation.check_sql(state, bad, message=msg)
        conversation.check_sql(state, good, message=msg)

    def test_a_date_condition_in_words_cannot_be_dropped(self):
        state = conversation.new_state()
        msg = "how many leads have an expected quote date in the next 30 days"
        with self.assertRaises(sql_guard.SQLRejected):
            conversation.check_sql(state, "SELECT COUNT(*) FROM `tabPartner Directory` p WHERE p.expected_quote_date IS NOT NULL", message=msg)
        conversation.check_sql(state, "SELECT COUNT(*) FROM `tabPartner Directory` p WHERE p.expected_quote_date BETWEEN CURDATE() AND DATE_ADD(CURDATE(), INTERVAL 30 DAY)", message=msg)

    def test_a_plain_data_question_is_never_small_talk(self):
        self.assertTrue(rag._DATA_REQUEST.search("how many Discussed leads also have a received quote"))
        self.assertFalse(rag._DATA_REQUEST.search("hello, thanks"))
        self.assertFalse(rag._DATA_REQUEST.search("what can you do"))

    def test_a_query_the_database_refuses_is_written_again_once(self):
        import sql_guard as g
        calls = []
        def fake_generate(*a, **k):
            calls.append(k.get("notes"))
            return "SELECT 1 FROM `tabPartner Directory` p", ""
        runs = [RuntimeError('ERP rejected query (500): pymysql.err.OperationalError: (4074, "Window functions can not be used")'), [{"n": 1}]]
        def fake_run(sql, erp=None, timeout=60):
            r = runs.pop(0)
            if isinstance(r, Exception):
                raise r
            return r
        with mock.patch.object(rag, "generate_sql", fake_generate), mock.patch.object(rag, "retrieve", return_value=[]),                 mock.patch.object(rag.auth, "run_sql", fake_run), mock.patch.object(rag, "write_answer", return_value="ok"):
            out = rag._run(conversation.new_state(), "how many leads", "DATA", [], None, None)
        self.assertEqual(len(calls), 2)
        self.assertIn("failed in MariaDB", calls[1][-1])
        self.assertEqual(out["rows"], [{"n": 1}])

    def test_groups_with_no_quotes_instruction(self):
        state = conversation.new_state()
        self.assertIn("GROUPS WITH NO QUOTES", conversation.sql_instructions(state, "list of segments that have leads but no quotes at all"))
        self.assertNotIn("GROUPS WITH NO QUOTES", conversation.sql_instructions(state, "how many quotes were received"))

    def test_taking_a_filter_out_by_name(self):
        base = {**conversation.new_state(), "subject": "organizations", "filters": {"referred by": "Nadia", "qualified": "Yes"}}
        s = conversation.merge(base, {}, "forget the qualified one")
        self.assertEqual(s["filters"], {"referred by": "Nadia"})
        s = conversation.merge({**base, "filters": {"city": "Lakeside", "segment": "Cleaning"}}, {}, "remove the city filter")
        self.assertEqual(s["filters"], {"segment": "Cleaning"})

    def test_exclude_keeps_a_not_and_adds_up(self):
        s = conversation.merge(conversation.new_state(), {"subject": "organizations", "filters": {"lead source": "Google"}}, "exclude Google")
        self.assertEqual(s["filters"]["lead source"], "not Google")
        s = conversation.merge(s, {"filters": {"lead source": "Website"}}, "exclude Website too")
        self.assertEqual(s["filters"]["lead source"], "not Google, Website")
        self.assertEqual(conversation.excluded_filters(s, "exclude Website too"), [("lead source", "Google"), ("lead source", "Website")])

    def test_city_and_segment_named_in_the_message_are_remembered(self):
        s = conversation.merge(conversation.new_state(), {"subject": "organizations"}, "list of cleaning leads in Lakeside")
        self.assertEqual((s["filters"].get("city"), s["filters"].get("segment")), ("Lakeside", "Cleaning"))
        s2 = conversation.merge(s, {}, "now Riverton")
        self.assertEqual(s2["filters"]["city"], "Riverton")
        s3 = conversation.merge(s, {}, "remove the Lakeside filter")
        self.assertNotIn("city", s3["filters"])

    def test_day_before_yesterday(self):
        from datetime import date
        d = conversation.resolve_date("day before yesterday", today=date(2026, 12, 4))
        self.assertEqual((d["from"], d["to"]), ("2026-12-02", "2026-12-02"))

    def test_how_many_with_a_threshold_is_one_number_and_which_one_is_limit_1(self):
        state = conversation.new_state()
        listing = "SELECT p.company_name, COUNT(c.name) n FROM `tabPartner Directory` p JOIN `tabQuote Record` c ON c.parent = p.name GROUP BY p.name HAVING COUNT(c.name) > 3"
        with self.assertRaises(sql_guard.SQLRejected):
            conversation.check_sql(state, listing, message="how many leads have more than 3 quotes")
        counted = "SELECT COUNT(*) FROM `tabPartner Directory` p WHERE p.name IN (SELECT c.parent FROM `tabQuote Record` c GROUP BY c.parent HAVING COUNT(*) > 3)"
        conversation.check_sql(state, counted, message="how many leads have more than 3 quotes")
        every = "SELECT c.type_of_segment, COUNT(*) FROM `tabQuote Record` c GROUP BY 1 ORDER BY 2 DESC"
        with self.assertRaises(sql_guard.SQLRejected):
            conversation.check_sql(state, every, message="which segment has the highest rejection rate")
        conversation.check_sql(state, every + " LIMIT 1", message="which segment has the highest rejection rate")
        conversation.check_sql(state, every, message="which segments have the most quotes")

    def test_a_removal_is_not_forced_back_into_the_query(self):
        state = conversation.new_state()
        conversation.check_sql(state, "SELECT COUNT(*) FROM `tabPartner Directory` p", message="remove the qualified filter")

    def test_referrers_are_read_from_the_words_and_replaced_by_the_next_person(self):
        self.assertEqual(conversation._referrers("segment wise leads referred by robin casey"), ["robin casey"])
        self.assertEqual(conversation._referrers("report of reffered by robin casey , dj , nadia type of main segment"), ["robin casey", "dj", "nadia"])
        self.assertEqual(conversation._referrers("add referred by in the report"), [])
        s = conversation.merge(conversation.new_state(), {"subject": "organizations", "group_by": ["segment"]}, "segment wise leads referred by robin casey")
        self.assertEqual(s["filters"]["referred by"], "robin casey")
        s = conversation.merge(s, {"filters": {"account manager": "dj"}}, "now for dj instead")
        self.assertEqual(s["filters"], {"referred by": "dj"})

    def test_underscore_names_are_not_cities(self):
        self.assertEqual(conversation._named_values("count of leads excluding referral type Test_Agents1", "p.city"), [])

    def test_how_many_groups_may_be_answered_with_a_window_count(self):
        state = conversation.new_state()
        sql = "SELECT COUNT(*) OVER () AS n FROM `tabPartner Directory` p GROUP BY p.city HAVING COUNT(*) < 10 LIMIT 1"
        conversation.check_sql(state, sql, message="how many cities have fewer than 10 leads")

    def test_value_of_the_other_closed_list_moves_there_and_exclusions_add_up(self):
        s = conversation.merge(conversation.new_state(), {"subject": "organizations", "filters": {"lead source": "Test_Agents1"}},
                               "lead source wise count of leads excluding referral type Test_Agents1")
        self.assertEqual(s["filters"], {"referral type": "not Test_Agents1"})
        s = conversation.merge(conversation.new_state(), {"subject": "organizations", "group_by": ["lead source"]}, "leads by lead source")
        s = conversation.merge(s, {}, "exclude Google")
        s = conversation.merge(s, {}, "exclude Website too")
        self.assertEqual(s["filters"], {"lead source": "not Google, Website"})

    def test_qualified_leads_is_remembered_but_qualified_as_a_column_is_not(self):
        s = conversation.merge(conversation.new_state(), {"subject": "organizations"}, "list contacts of qualified cleaning leads in Lakeside")
        self.assertEqual(s["filters"].get("qualified"), "Yes")
        s = conversation.merge(conversation.new_state(), {"subject": "organizations"}, "top 5 referred by with the number of leads and qualified yes count")
        self.assertNotIn("qualified", s["filters"])
        self.assertNotIn("referred by", s["filters"])

    def test_leaving_a_value_out_keeps_the_rows_with_no_value(self):
        state = {**conversation.new_state(), "filters": {"lead source": "not Google"}}
        msg = "exclude Google"
        with self.assertRaises(sql_guard.SQLRejected):
            conversation.check_sql(state, "SELECT p.lead_source, COUNT(*) FROM `tabPartner Directory` p WHERE NOT p.lead_source IN ('Google') GROUP BY 1", message=msg)
        conversation.check_sql(state, "SELECT p.lead_source, COUNT(*) FROM `tabPartner Directory` p WHERE (p.lead_source IS NULL OR p.lead_source <> 'Google') GROUP BY 1", message=msg)


class ReferralWords(unittest.TestCase):
    def test_eo_means_general_organisers(self):
        self.assertEqual(conversation.real_value("referral type", "Not EO"), "Event Organisers")

    def test_referral_eo_filter_becomes_referral_type(self):
        s = conversation.merge(None, {"subject": "organizations", "filters": {"referral eo": "Event Organisers"}},
                               "take from referral eo")
        self.assertEqual(s["filters"], {"referral type": "Event Organisers"})


class StopButton(unittest.TestCase):
    def test_a_stopped_question_leaves_nothing_behind(self):
        old = storage.DB_PATH
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as d:
            storage.DB_PATH = os.path.join(d, "t.db")
            try:
                import server
                storage.init()
                user = {"user": "u", "erp": None, "token": "t"}

                def answer(*a, **k):   # Stop is pressed while the answer is being written
                    self.assertEqual(server.stop(server.Stop(request_id="r1"), user), {"stopped": True})
                    return {"question": "q", "intent": "data", "rows": [], "answer": "a", "state": {"x": 1}}

                with mock.patch.object(server.rag, "ask", answer), mock.patch.object(server, "limited", return_value=False):
                    out = server.ask(server.Q(question="q", request_id="r1"), mock.Mock(), user)
                self.assertEqual((out, storage.list_conversations("u"), server._running), ({"stopped": True}, [], {}))
                self.assertEqual(server.stop(server.Stop(request_id="r1"), user), {"stopped": False})
                with mock.patch.object(server.rag, "ask", side_effect=llm.Unavailable("ssl")), \
                        mock.patch.object(server, "limited", return_value=False), self.assertRaises(server.HTTPException) as down:
                    server.ask(server.Q(question="Hi"), mock.Mock(), user)
                self.assertEqual((down.exception.status_code, down.exception.detail), (503, server.AI_DOWN))
                self.assertEqual(storage.list_conversations("u"), [])   # no empty chat is left behind
            finally:
                storage.DB_PATH = old


class ShareWithAdmin(unittest.TestCase):
    def test_a_copy_of_your_own_chat_reaches_only_the_admin(self):
        old = storage.DB_PATH
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as d:
            storage.DB_PATH = os.path.join(d, "t.db")
            try:
                import server
                storage.init()
                ann, boss = {"user": "ann@x.com", "full_name": "Ann"}, {"user": "Boss@x.com", "full_name": "Boss"}
                cid = storage.create_conversation(ann["user"], "Catering")["id"]
                storage.add_message(cid, "user", "list catering")
                storage.add_message(cid, "assistant", "done", "data", [{"city": "Greenfield"}], "list catering", "SELECT secret")
                with mock.patch.object(server.config, "ADMINS", {"boss@x.com"}), mock.patch.object(server, "limited", return_value=False):
                    server.share(server.Share(kind="chat", conversation_id=cid), ann)
                    server.share(server.Share(kind="prompt", text="my own"), boss)
                    with self.assertRaises(server.HTTPException):   # not your chat
                        server.share(server.Share(kind="chat", conversation_id=cid), boss)
                    with self.assertRaises(server.HTTPException):   # not the admin
                        server.admin_only(ann)
                    self.assertTrue(server.admin_only(boss))
                storage.delete(cid, ann["user"])   # the shared copy stays
                items = server.shared_list(boss)
                self.assertEqual([(i["kind"], i["from_user"]) for i in items], [("prompt", "Boss@x.com"), ("chat", "ann@x.com")])
                chat = server.shared_item(items[1]["id"], boss)
                self.assertEqual(chat["messages"][1]["rows"], [{"city": "Greenfield"}])
                self.assertNotIn("secret", json.dumps(chat))
            finally:
                storage.DB_PATH = old


class FakeErp:
    """The few ERP calls storage_erp makes, with the owner-only rule."""

    def __init__(self):
        self.docs, self.deleted, self.shared, self.n = {}, [], [], 0

    def reply(self, status, body):
        return mock.Mock(ok=status == 200, status_code=status, text=json.dumps(body), json=lambda: body)

    def request(self, method, url, headers=None, params=None, json=None, data=None, timeout=None):
        import json as j
        me = headers["Cookie"].split("=")[1]
        path = url.split("/api/")[1].split("/")
        if path[0] == "method":
            self.shared.append((data["name"], data["user"]))
            return self.reply(200, {})
        table = self.docs.setdefault(path[1], {})
        visible = {k: d for k, d in table.items() if d["owner"] == me or (k, me) in self.shared}
        if method == "POST":
            self.n += 1
            name = json.get("chat_id") or f"d{self.n}"
            table[name] = {**json, "name": name, "owner": me}
            return self.reply(200, {"data": table[name]})
        if len(path) == 2:
            rows = [d for d in visible.values() if all(d.get(f) == v for f, _, v in j.loads(params["filters"]))]
            field, way = params["order_by"].split()
            rows.sort(key=lambda d: d.get(field) or 0, reverse=way == "desc")
            return self.reply(200, {"data": rows[:params["limit_page_length"]]})
        if path[2] not in visible:
            return self.reply(403, {})
        if method == "PUT":
            table[path[2]].update(json)
        if method == "DELETE":
            self.deleted.append(table.pop(path[2]))
        return self.reply(200, {"data": table.get(path[2], {})})


class ChatsInTheErp(unittest.TestCase):
    def test_owner_only_blank_before_delete_and_shares(self):
        import storage_erp as store
        erp = FakeErp()
        signed = mock.Mock(ok=True, json=lambda: {"message": "someone"})
        ann = {"cookies": {"sid": "ann@x.com"}}
        boss = {"cookies": {"sid": "boss@x.com"}}
        with mock.patch.object(store._http, "request", erp.request), mock.patch.object(store._http, "get", return_value=signed), \
                mock.patch.object(store.config, "ADMINS", {"boss@x.com"}):
            with self.assertRaises(store.StoreError):   # nobody signed in: never the API key
                store.list_memories("ann@x.com")
            with auth.acting_as(ann):
                cid = store.create_conversation("ann@x.com", "Catering")["id"]
                store.set_state(cid, {"subject": "calls"})
                store.add_message(cid, "user", "secret question")
                store.add_message(cid, "assistant", "secret answer", "data", [{"phone": "555"}], "q", "SELECT 1")
                self.assertEqual([(m["id"], m["role"], m["rows"]) for m in store.get_messages(cid)],
                                 [(1, "user", []), (2, "assistant", [{"phone": "555"}])])
                self.assertEqual(store.get_state(cid), {"subject": "calls"})
                self.assertIsNone(store.get_conversation("../User/ann", "ann@x.com"))
                store.add_memory("ann@x.com", "use Greenfield")
                number = store.list_memories("ann@x.com")[0]["id"]
                self.assertIsInstance(number, int)
                store.add_share("ann@x.com", "Ann", "chat", "Catering", [{"role": "user", "content": "hi"}])
            with auth.acting_as(boss):
                self.assertIsNone(store.get_conversation(cid, "boss@x.com"))   # not shared as a chat
                item = store.list_shares()[0]
                self.assertEqual(store.get_share(item["id"])["messages"], [{"role": "user", "content": "hi"}])
                store.delete_share(item["id"])
                self.assertEqual(store.list_shares(), [])
            with auth.acting_as(ann):
                store.delete_memory("ann@x.com", number)
                store.delete(cid, "ann@x.com")
                self.assertEqual(store.list_conversations("ann@x.com"), [])
        left = json.dumps(erp.deleted)
        self.assertEqual(len(erp.deleted), 4)   # memory, two messages, chat
        for text in ("secret", "555", "use Greenfield", "Catering", "calls"):
            self.assertNotIn(text, left)

    def test_each_request_acts_as_its_own_user(self):
        import server
        from fastapi.testclient import TestClient
        who = {"erp": {"user": "ann@x.com", "cookies": {"sid": "ann"}}, "user": "ann@x.com", "full_name": "Ann", "token": "t"}
        seen = []

        def listing(user):
            seen.append(auth.CALLER.get())
            if len(seen) > 1:
                raise auth.SessionExpired()
            return []

        server.app.dependency_overrides[server.current_user] = lambda: who
        try:
            with mock.patch.object(server.storage, "list_conversations", listing), mock.patch.object(server, "_end_session"):
                client = TestClient(server.app)   # not used as a context manager: the server does not "start", so no ERP storage
                self.assertEqual(client.get("/chats").status_code, 200)
                self.assertEqual(client.get("/chats").status_code, 401)
        finally:
            server.app.dependency_overrides.clear()
        self.assertEqual(seen, [who["erp"], who["erp"]])
        self.assertIsNone(auth.CALLER.get())

    def test_the_shared_connection_keeps_no_cookie(self):
        import storage_erp as store
        import http.server, threading
        seen = []

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                seen.append(self.headers.get("Cookie"))
                self.send_response(200)
                self.send_header("Set-Cookie", "sid=someone-else; Path=/")
                self.send_header("Content-Length", "2")
                self.end_headers()
                self.wfile.write(b"{}")

            def log_message(self, *a):
                pass

        server = http.server.HTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        try:
            url = f"http://127.0.0.1:{server.server_port}/"
            store._http.get(url, headers={"Cookie": "sid=ann"})
            store._http.get(url, headers={"Cookie": "sid=bob"})
            store._http.get(url)
        finally:
            server.shutdown()
            server.server_close()
        self.assertEqual(seen, ["sid=ann", "sid=bob", None])
        self.assertEqual(len(store._http.cookies), 0)


class SpeechScript(unittest.TestCase):
    def run_script(self, user, **form):
        src = pathlib.Path(BASE, "webpage", "rag_stt_server_script.py").read_text(encoding="utf8")
        for mark, value in (("__API_USER__", "api@x.com"), ("__ALLOWED_USERS__", "['ann@x.com']"), ("__LLM_URL__", "http://proxy"),
                            ("__LLM_KEY__", "k")):
            src = src.replace(mark, value)
        sent, frappe = {}, mock.Mock()
        frappe.session.user, frappe.form_dict, frappe.response = user, form, {}
        frappe.throw.side_effect = PermissionError
        frappe.make_post_request.side_effect = lambda url, headers, data: sent.update(data=data) or {"text": "hello"}
        exec(src, {"frappe": frappe})
        return sent["data"], frappe.response["message"]

    def test_the_recorded_bytes_reach_whisper_unchanged(self):
        recording = bytes(range(256)) * 3
        body, said = self.run_script("Ann@x.com", audio=recording.decode("latin-1"), kind="webm")
        self.assertIn(b"\r\n\r\n" + recording + b"\r\n--", body)
        self.assertEqual(said, "hello")
        for user, form in (("eve@x.com", {"audio": "a", "kind": "webm"}), ("ann@x.com", {"audio": "a", "kind": 'x"\r\n'}),
                           ("ann@x.com", {"audio": "", "kind": "webm"})):
            with self.assertRaises(PermissionError):
                self.run_script(user, **form)


class ContactStatusHeading(unittest.TestCase):
    def test_status_columns_get_one_heading_and_move_together(self):
        rows, _ = rag.to_pivot([{"Account Manager": "a", "Total Calls": 3, "Discussed": 2, "NR & VM": 1, "NIS": 0, "Other": 0}])
        out = rag.under_headings(rows)
        self.assertEqual(list(out[0]), ["Account Manager", "Grand Total", "Contact Status / Discussed",
                                        "Contact Status / NR & VM", "Contact Status / NIS"])   # an all-zero NIS stays
        self.assertEqual(out[-1]["Contact Status / Discussed"], 2)
        moved = conversation.drop_columns(out, [], [*list(out[0])[2:], "Grand Total"])   # the whole block moved left
        self.assertEqual(list(moved[0])[-1], "Grand Total")
        plain = [{"City": "x", "Discussed": 1}, {"City": "y", "Other": 2}]
        self.assertEqual(rag.under_headings(plain), plain)   # one status alone is not a group
        quotes = [{"City": "x", "Requested": 1, "Received": 0}]
        self.assertEqual(rag.under_headings(quotes, "quotes requested and received"), quotes)
        self.assertEqual(list(rag.under_headings(quotes, "add quote status")[0]), ["City", "Quote Status / Requested", "Quote Status / Received"])

    def test_adding_contact_status_makes_columns_not_a_grouping(self):
        state = {**conversation.new_state(), "subject": "calls", "metrics": ["calls"], "group_by": ["account manager"]}
        s = conversation.merge(state, {"group_by": ["account manager", "contact status"]}, "add contact status")
        self.assertEqual((s["group_by"], s["show"]), (["account manager"], conversation.STATUS_COLUMNS))
        self.assertIn("CONTACT STATUS AS COLUMNS", conversation.sql_instructions(s, "only today"))
        both = conversation.merge(s, {"group_by": ["account manager", "quote status"]}, "add quote status")
        self.assertEqual((both["group_by"], both["show"]),
                         (["account manager"], f"{conversation.STATUS_COLUMNS}, {conversation.QUOTE_COLUMNS}"))
        later = conversation.merge(both, {"show": "quote status"}, "add quote status")   # the router's wording cannot undo it
        self.assertEqual(later["show"], both["show"])
        self.assertEqual(conversation.merge(both, {"date": "yesterday"}, "now for yesterday")["show"], both["show"])
        for wrong in ("SELECT m.modified_by1, SUM(p.contact_status = 'Discussed') AS `Discussed` FROM t",
                      "SELECT m.modified_by1, COUNT(*) AS `Calls` FROM t"):
            with self.assertRaises(sql_guard.SQLRejected):
                conversation.check_sql({**s, "date": None}, wrong)


class ChatTitle(unittest.TestCase):
    def test_written_title_does_not_overwrite_a_rename(self):
        old = storage.DB_PATH
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as d:
            storage.DB_PATH = os.path.join(d, "t.db")
            try:
                import server   # after DB_PATH: importing it prepares the database
                storage.init()
                a, b = storage.create_conversation("u", "first words")["id"], storage.create_conversation("u", "my name")["id"]
                with mock.patch.object(server, "_make_title", return_value="Written Title"):
                    server._title_later(a, "u", "first words", "q", "a")
                    server._title_later(b, "u", "first words", "q", "a")
                self.assertEqual([storage.get_conversation(x, "u")["title"] for x in (a, b)], ["Written Title", "my name"])
            finally:
                storage.DB_PATH = old


def schedule_script(today="2026-12-08", jobs=(), data=()):
    """The ERP cron script with a stand-in `frappe`. Returns its names, so single functions can be checked."""
    import importlib.util
    spec = importlib.util.spec_from_file_location("deploy", os.path.join(os.path.dirname(__file__), "..", "webpage", "deploy.py"))
    deploy = importlib.util.module_from_spec(spec)
    with mock.patch.object(sys, "argv", ["deploy.py"]), mock.patch("builtins.print"):
        spec.loader.exec_module(deploy)

    def getdate(v):
        return date.fromisoformat(str(v)[:10])
    utils = type("U", (), {"add_days": staticmethod(lambda d, n: getdate(d) + timedelta(n)), "getdate": staticmethod(getdate),
                           "get_first_day": staticmethod(lambda d: getdate(d).replace(day=1))})

    class Frappe:
        @staticmethod
        def throw(message):
            raise PermissionError(message)

        @staticmethod
        def get_all(*a, **k):
            return list(jobs)
    Frappe.utils = utils
    Frappe.db = type("D", (), {"sql": staticmethod(lambda q, as_dict: [dict(r) for r in data])})
    names = {"frappe": Frappe, "json": json}
    exec(deploy.schedule_script(), names)
    return names


class Schedules(unittest.TestCase):
    def test_next_time_is_in_the_persons_own_zone(self):
        zone = ZoneInfo("Asia/Kolkata")
        friday = datetime(2026, 12, 4, 10, 0, tzinfo=zone).timestamp()
        at = lambda every, day=0: datetime.fromtimestamp(schedules.next_time(every, "09:00", day, "Asia/Kolkata", friday), zone)
        self.assertEqual((at("daily").day, at("daily").hour), (5, 9))
        self.assertEqual(at("weekdays").day, 5)     # Saturday morning in India is still the US Friday
        saturday = datetime(2026, 12, 5, 10, 0, tzinfo=zone).timestamp()
        after = schedules.next_time("weekdays", "09:00", 0, "Asia/Kolkata", saturday)
        self.assertEqual(datetime.fromtimestamp(after, zone).day, 8)   # the US weekend is skipped
        self.assertEqual(at("weekly", 4).day, 11)   # this Friday's time has passed

    def test_the_erp_counts_periods_like_the_chatbot(self):
        period = schedule_script()["period"]
        labels = ["today", "yesterday", "day before yesterday", "this week", "last week", "this month", "last month",
                  "this year", "last year", "last 7 days", "past 30 days"]
        for today in (date(2026, 12, 7), date(2026, 1, 1), date(2026, 3, 1)):
            for label in labels:
                ours = conversation.resolve_date(label, today)
                self.assertEqual(tuple(map(str, period(label, today))), (ours["from"], ours["to"]), (label, today))
        self.assertIsNone(period("2026-12-07", date(2026, 12, 8)))   # a fixed date does not move

    def test_the_erp_builds_totals_like_the_chatbot(self):
        script = schedule_script()
        for rows in ([{"Name": "A", "Discussed": 2, "NR & VM": 1.0, "Other": 0}, {"Name": None, "Discussed": 0, "NR & VM": 3, "Other": 0}],
                     [{"Name": "A", "Total Calls": 3, "Discussed": 1, "Avg Score": 2.5}],
                     [{"Name": "A", "Calls": 3, "Quotes Requested": 1, "Quotes Received": 0}],
                     [{"Name": "A", "City": "x", "Zip": 1, "Count": 2}], [{"Name": "A", "Count": 2}]):
            skip = [c for c in rows[0] if rag._NOT_ADDITIVE.search(c)]
            self.assertEqual(script["pivot"](rows, skip), rag.to_pivot(rows)[0], rows)
        rows = [{"N": "b", "A": 1, "B": 2}, {"N": "a", "A": None, "B": 1}, {"N": "Grand Total", "A": 1, "B": 3}]
        layout = {"hide": ["B"], "order": ["B", "A"], "sort": ["A", "desc"]}
        self.assertEqual(script["arrange"](rows, layout), conversation.drop_columns(rows, ["B"], ["B", "A"], ["A", "desc"]))

    def test_the_erp_sandbox_can_run_it(self):
        code = [line.split("#")[0] for line in read(os.path.join("webpage", "rag_schedule_server_script.py")).splitlines()]
        for banned in ("strftime", "import ", "next("):   # each of these fails only on the ERP, at run time
            self.assertEqual([line for line in code if banned in line], [], banned)
        import ast
        tree = ast.parse(read(os.path.join("webpage", "rag_schedule_server_script.py")).replace("__GUARD__", "    pass"))
        unpacked = [n.lineno for n in ast.walk(tree) if isinstance(n, (ast.Tuple, ast.List)) and isinstance(n.ctx, ast.Store)]
        self.assertEqual(unpacked, [])

    def test_the_dates_move_with_the_calendar(self):
        sql = ("SELECT COUNT(*) AS `Calls` FROM `tabX` WHERE `d` >= '2026-12-07 00:00:00' AND `d` < '2026-12-08' "
               "AND `e` BETWEEN '2026-12-07' AND '2026-12-07' AND `f` = '2025-01-01'")
        blank, found = schedules.blank_dates(sql, "2026-12-07", "2026-12-07")
        self.assertEqual(found, 4)
        self.assertIn(">= '__D_FROM__ 00:00:00'", blank)
        self.assertIn("< '__D_NEXT__'", blank)
        self.assertIn("BETWEEN '__D_FROM__' AND '__D_TO__'", blank)
        self.assertIn("'2025-01-01'", blank)   # a date the person fixed stays
        self.assertTrue(schedules.moving("last week"))
        self.assertFalse(schedules.moving("2026-12-07"))

    def test_the_erp_checks_the_saved_query_again(self):
        script = schedule_script(data=[{"City": "x"}])
        table = f"`{config.TABLE}`"
        built = script["build"](f"SELECT `city` AS `City` FROM {table} WHERE `d` = '__D_FROM__'", {}, ("2026-12-07",) * 2)
        self.assertEqual(built, [{"title": None, "rows": [{"City": "x"}]}])
        for bad in ("SELECT `name` FROM `tabUser`", f"DELETE FROM {table}", f"SELECT 1 FROM {table}; DROP TABLE x"):
            with self.assertRaises(PermissionError, msg=bad):
                script["build"](bad, {}, None)
        with self.assertRaises(PermissionError):   # a split value cannot break out of its quotes into another table
            script["build"](f"SELECT `city` FROM {table} WHERE `t` = '__SPLIT__' UNION SELECT `name` FROM `tabUser`",
                            {"sections": ["a"]}, None)

    def test_the_report_keeps_its_layout(self):
        state = conversation.new_state()
        state.update(date=conversation.resolve_date("today", date(2026, 12, 7)), hide=["City"], turns=[{"question": "calls today",
                     "sql": "SELECT `p`.`n` AS `Name`, 1 AS `Discussed`, 2 AS `NIS` FROM `t` AS `p` WHERE `d` = '2026-12-07'"}])
        sql, spec, kept = schedules.prepare("calls today", state)
        self.assertIn("__D_FROM__", sql)
        self.assertEqual((spec["label"], spec["hide"], spec["headings"]["NIS"]), ("today", ["City"], "Contact Status / NIS"))
        with self.assertRaises(ValueError):
            schedules.prepare("x", {"turns": []})


if __name__ == "__main__":
    unittest.main()


class EditColumns(unittest.TestCase):
    COLS = ["Organization", "Phone", "Requested", "Requested (Yes or No)"]

    def state(self):
        return {**conversation.new_state(), "subject": "organizations", "columns": self.COLS, "sql_columns": self.COLS}

    def test_taking_a_column_out_hides_it_and_the_rest_stays(self):
        s = conversation.apply_edit(self.state(), {"group_by": [], "fields": [], "filters": [], "keep_date": False, "columns": ["Organization", "Requested"]})
        self.assertEqual(s["hide"], ["Phone", "Requested (Yes or No)"])
        rows = conversation.drop_columns([{"Organization": "A", "Phone": "1", "Requested": 2, "Requested (Yes or No)": "Yes"}], s["hide"])
        self.assertEqual(list(rows[0]), ["Organization", "Requested"])

    def test_a_new_filter_keeps_the_columns(self):
        s = conversation.merge(self.state(), {}, "referred by robin")
        self.assertTrue(s["keep_columns"])
        self.assertIn("KEEP THE SAME COLUMNS", conversation.sql_instructions(s, "referred by robin"))

    def test_a_new_subject_starts_without_columns(self):
        s = conversation.merge(self.state(), {"subject": "calls"}, "now show calls")
        self.assertEqual(s["columns"], [])

    def test_the_first_column_cannot_be_hidden(self):
        s = conversation.apply_edit(self.state(), {"group_by": [], "fields": [], "filters": [], "keep_date": False, "columns": []})
        self.assertNotIn("Organization", s["hide"])


class AiCallsAsTheUser(unittest.TestCase):
    def sent(self, erp):
        with mock.patch.object(auth.requests, "post", return_value=mock.Mock(status_code=200, json=lambda: {"message": 1})) as post:
            if erp:
                with auth.acting_as(erp):
                    auth.llm_relay("chat", {})
            else:
                auth.llm_relay("chat", {})
        return post.call_args.kwargs

    def test_a_signed_in_person_is_used_instead_of_the_api_key(self):
        kw = self.sent({"user": "a@x.com", "cookies": {"sid": "1"}})
        self.assertEqual(kw["cookies"], {"sid": "1"})
        self.assertNotIn("headers", kw)

    def test_with_no_one_signed_in_the_api_key_is_used(self):
        self.assertEqual(self.sent(None)["headers"], config.AUTH)

    def test_the_erp_script_checks_the_user_and_the_model(self):
        script = read(os.path.join("webpage", "rag_llm_server_script.py"))
        for part in ("user not in __ALLOWED_USERS__", "not in __MODELS__"):
            self.assertIn(part, script)


class ArrangedColumns(unittest.TestCase):
    ROWS = [{"Name": "b", "City": "x", "Calls": 2}, {"Name": "a", "City": None, "Calls": 10}, {"Name": "Grand Total", "City": None, "Calls": 12}]

    def test_order_and_sort_keep_the_total_last(self):
        out = conversation.drop_columns(self.ROWS, [], ["Calls", "City"], ["Calls", "desc"])
        self.assertEqual(list(out[0]), ["Name", "Calls", "City"])
        self.assertEqual([r["Name"] for r in out], ["a", "b", "Grand Total"])

    def test_the_panel_choice_is_kept_in_the_state(self):
        state = {**conversation.new_state(), "columns": ["Name", "City", "Calls"]}
        s = conversation.apply_edit(state, {"group_by": [], "fields": [], "filters": [], "keep_date": False,
                                            "columns": ["Name", "Calls"], "sort": ["Calls", "asc"]})
        self.assertEqual((s["hide"], s["sort"]), (["City"], ["Calls", "asc"]))
        view = conversation.report_view(s)
        self.assertEqual((view["columns"], view["hidden"], view["locked"]), (["Name", "Calls"], ["City"], "Name"))
        bad = conversation.apply_edit(state, {"columns": ["Name"], "sort": ["nope", "sideways"]})
        self.assertEqual(bad["sort"], [])
