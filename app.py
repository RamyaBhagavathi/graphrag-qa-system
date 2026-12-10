"""Streamlit demo for the GraphRAG knowledge-graph QA system.

Put this file in the root of the graphrag-qa-system repo.
Run locally:   streamlit run app.py
Secrets (local): your existing .env file works.
Secrets (cloud): add them in the host's "Secrets" settings, never in GitHub.
"""
import json
import os
import time

import streamlit as st
from dotenv import load_dotenv
from google import genai
from google.genai import types
from neo4j import GraphDatabase

load_dotenv(override=True)

MODEL = "gemini-3.1-flash-lite"   # same model as the benchmark scripts
MAX_QUESTION_CHARS = 300          # protects your free Gemini quota
MAX_QUESTIONS_PER_SESSION = 15

EXAMPLES = [
    "Which Anthropic co-founder was previously OpenAI's Vice President of Research?",
    "Which Anthropic co-founder previously worked at Baidu?",
    "Which university awarded Dario Amodei his PhD?",
    "In November 2023, OpenAI's board approached the head of which company about replacing Sam Altman?",
]


def secret(name, default=None):
    """Read a setting from Streamlit secrets (cloud) or environment (.env)."""
    try:
        if name in st.secrets:
            return st.secrets[name]
    except Exception:
        pass
    return os.getenv(name, default)


@st.cache_resource
def get_clients():
    gemini = genai.Client(
        api_key=secret("GOOGLE_API_KEY"),
        http_options=types.HttpOptions(timeout=90000),
    )
    driver = GraphDatabase.driver(
        secret("NEO4J_URI"),
        auth=(secret("NEO4J_USERNAME"), secret("NEO4J_PASSWORD")),
    )
    return gemini, driver


def ask_gemini(gemini, prompt, retries=3):
    for attempt in range(retries):
        try:
            return gemini.models.generate_content(model=MODEL, contents=prompt).text.strip()
        except Exception:
            time.sleep(5 * (attempt + 1))
    return None


def clean_json(text):
    if text.startswith("```"):
        text = text.strip("`")
        if text.startswith("json"):
            text = text[4:]
        text = text.strip()
    return text


def get_all_entity_names(driver, database):
    with driver.session(database=database) as session:
        return [r["name"] for r in session.run("MATCH (n:Entity) RETURN n.name AS name")]


def find_entities(gemini, question, all_names):
    q = question.lower()
    found = [n for n in all_names if len(n) > 2 and n.lower() in q]  # match by name in code first
    prompt = (
        "Here is a list of entity names from a knowledge graph:\n"
        + json.dumps(all_names)
        + "\n\nQuestion: " + question
        + "\n\nReturn ONLY a JSON array (no other text) containing the names from the list "
        "that this question is about. Use the names exactly as written in the list. "
        "If none match, return []."
    )
    reply = ask_gemini(gemini, prompt)  # the LLM is the backup
    if reply:
        try:
            for name in json.loads(clean_json(reply)):
                if name in all_names and name not in found:
                    found.append(name)
        except json.JSONDecodeError:
            pass
    return found


DIRECT_QUERY = """
MATCH (x:Entity {name: $name})-[r:RELATED_TO]-(y:Entity)
RETURN DISTINCT startNode(r).name AS source, r.type AS rel, endNode(r).name AS target
"""
INDIRECT_QUERY = """
MATCH p = (x:Entity {name: $name})-[:RELATED_TO*2]-(y:Entity)
UNWIND relationships(p) AS r
WITH DISTINCT r
RETURN startNode(r).name AS source, r.type AS rel, endNode(r).name AS target
LIMIT 500
"""


def get_facts(driver, database, entity_name):
    facts = []
    with driver.session(database=database) as session:
        for query in (DIRECT_QUERY, INDIRECT_QUERY):
            for rec in session.run(query, name=entity_name):
                fact = (rec["source"], rec["rel"], rec["target"])
                if fact not in facts:
                    facts.append(fact)
    return facts


def graph_answer(question):
    gemini, driver = get_clients()
    database = secret("NEO4J_DATABASE", "neo4j")
    all_names = get_all_entity_names(driver, database)
    entities = find_entities(gemini, question, all_names)
    if not entities:
        return [], [], "I couldn't match your question to anything in the graph."
    facts = []
    for name in entities:
        for fact in get_facts(driver, database, name):
            if fact not in facts:
                facts.append(fact)
    fact_lines = "\n".join(f"{s} -- {rel} --> {t}" for s, rel, t in facts)
    prompt = (
        "Answer the question using ONLY the facts below. "
        "If the facts do not contain enough information, say so honestly.\n\n"
        "Facts:\n" + fact_lines + "\n\nQuestion: " + question
    )
    answer = ask_gemini(gemini, prompt) or "The language model is busy right now. Please try again in a minute."
    return entities, facts, answer


# ---------------------------------------------------------------- page
st.set_page_config(page_title="GraphRAG QA", page_icon="🕸️", layout="centered")
st.title("GraphRAG Knowledge-Graph QA")
st.caption(
    "Questions are answered by traversing a Neo4j knowledge graph built from four Wikipedia "
    "articles (Anthropic, Dario Amodei, OpenAI, Sam Altman). Built by Ramya B."
)

tab_ask, tab_results = st.tabs(["Ask a question", "Benchmark results"])

with tab_ask:
    if "asked" not in st.session_state:
        st.session_state.asked = 0
    if "question" not in st.session_state:
        st.session_state.question = ""

    st.write("Try an example:")
    for example in EXAMPLES:
        if st.button(example, key=example):
            st.session_state.question = example

    question = st.text_input("Or type your own question", key="question", max_chars=MAX_QUESTION_CHARS)

    if st.button("Ask", type="primary") and question.strip():
        if st.session_state.asked >= MAX_QUESTIONS_PER_SESSION:
            st.warning("Question limit reached for this session. Please refresh the page to continue.")
        else:
            st.session_state.asked += 1
            try:
                with st.spinner("Searching the knowledge graph..."):
                    entities, facts, answer = graph_answer(question.strip())
                st.subheader("Answer")
                st.write(answer)
                if entities:
                    st.caption("Entities found: " + ", ".join(entities))
                    with st.expander(f"Show the {len(facts)} graph facts the answer was based on"):
                        for s, rel, t in facts[:200]:
                            st.text(f"{s} -- {rel} --> {t}")
                        if len(facts) > 200:
                            st.caption(f"...and {len(facts) - 200} more")
            except Exception:
                st.error(
                    "Could not reach the graph database. The free Neo4j Aura instance pauses after "
                    "a few days of inactivity. The owner can resume it from the Aura console. "
                    "The Benchmark results tab still shows the saved results."
                )

with tab_results:
    st.markdown(
        """
**Test 1: 12 single-fact questions**

| System | Score |
|---|---|
| GraphRAG | 11/12 |
| Vector RAG (ChromaDB) | 11/12 |

**Test 2: 7 multi-hop questions** (answers need facts from different passages or articles)

| System | Score |
|---|---|
| GraphRAG | **7/7** |
| Vector RAG (ChromaDB) | 5/7 |

**Limitations:** the test set is small (19 scored questions), the multi-hop questions were
drafted by reading the graph (which favours the graph), and the extraction model sometimes
hallucinates facts. See the README on GitHub for details.
"""
    )
