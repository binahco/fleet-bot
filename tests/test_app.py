from __future__ import annotations

from datetime import datetime
from pathlib import Path

from bot_base import JsonRunStore
from fleet_bot.main import DEFAULT_DATASET, build_client, day_facts, judge_for, run_fleet_bot
from llm_client.provider import ProviderRequest, ProviderResponse
from test_kit import EvalDataset, run as run_evalset

STUB_TEXT = '{"date": "2026-09-30", "summary": "flota en verde hoy", "tasks": [], "watch": []}'


class FakeClock:
    def __init__(self, tick: float = 0.0, wall: datetime | None = None) -> None:
        self.tick = tick
        self.wall = wall or datetime(2026, 9, 30, 8, 0, 0)

    def monotonic(self) -> float:
        return self.tick

    def sleep(self, seconds: float) -> None:
        self.tick += seconds

    def now(self) -> datetime:
        return self.wall


class StubProvider:
    name = "stub"

    def __init__(self, text: str | None = None) -> None:
        self.text = text or STUB_TEXT
        self.calls = 0

    def complete(self, request: ProviderRequest) -> ProviderResponse:
        self.calls += 1
        self.last_request = request
        return ProviderResponse(text=self.text, model=request.model)

    def stream(self, request: ProviderRequest) -> list[str]:
        self.calls += 1
        return [self.text]


def mini_repo(tmp_path: Path, name: str) -> Path:
    repo = tmp_path / name
    (repo / "prompts").mkdir(parents=True)
    (repo / "core-consumer.yml").write_text(
        f"week: 9\nname: {name}\ncore_version: 0.9.0\nreused_modules: [llm-client]\n"
        "estimated_new_surface: 20\n"
    )
    (repo / "prompts" / "demo.md").write_text(
        "---\nid: demo\nversion: 0.1.0\nschema: demo-v1\neval: evals/demo.jsonl\n---\n# demo\n"
    )
    (repo / "evals").mkdir(exist_ok=True)
    (repo / "evals" / "demo.jsonl").write_text("{}\n")
    return repo


def test_el_ciclo_completo_corre_y_devuelve_digest(tmp_path) -> None:
    repos = [mini_repo(tmp_path, "algo")]
    clock = FakeClock()
    stub = StubProvider()
    out = tmp_path / "docs" / "metrics" / "evidence.html"
    digest = run_fleet_bot(repos, inner_provider=stub, store=tmp_path / "state.json", out_path=out, clock=clock)
    assert [r.status for r in digest.results] == ["ok", "ok", "ok"]
    assert "flota en verde hoy" in digest.text()
    assert out.exists()


def test_recurrencia_no_duplica_ejecucion_del_mismo_dia(tmp_path) -> None:
    repos = [mini_repo(tmp_path, "algo")]
    clock = FakeClock()
    stub = StubProvider()
    store = tmp_path / "state.json"
    first = run_fleet_bot(repos, inner_provider=stub, store=store, clock=clock)
    second = run_fleet_bot(repos, inner_provider=stub, store=store, clock=clock)
    assert [r.status for r in first.results] == ["ok", "ok", "ok"]
    assert [r.status for r in second.results] == ["skipped", "skipped", "skipped"]
    assert stub.calls == 1


def test_digest_salida_invalida_falla_y_no_marca_done(tmp_path) -> None:
    clock = FakeClock()
    stub = StubProvider(text="no es json")
    digest = run_fleet_bot([mini_repo(tmp_path, "algo")], inner_provider=stub, store=tmp_path / "state.json", clock=clock)
    assert [r.status for r in digest.results][2] == "failed"
    state = JsonRunStore(tmp_path / "state.json")
    assert state.last_run("digest") is None


def test_la_evidencia_avisa_cuando_el_modelo_no_tiene_precio(tmp_path) -> None:
    repo = mini_repo(tmp_path, "algo")
    (repo / "cassettes").mkdir()
    (repo / "cassettes" / "demo.jsonl").write_text(
        '{"model": "modelo-sin-precio", "request": [], "response": '
        '{"text": "x", "model": "modelo-sin-precio"}}\n'
    )
    digest = run_fleet_bot(
        [repo], inner_provider=StubProvider(), store=tmp_path / "state.json", clock=FakeClock()
    )
    assert "1 repo(s) con modelo fuera de la tabla de precios" in digest.text()


def _con_secreto(tmp_path: Path) -> Path:
    repo = mini_repo(tmp_path, "roto")
    (repo / "config.py").write_text('T = "ghp_' + "AbCdEfGhIjKlMnOpQrStUvWxYz123456" + '"\n')
    return repo


def test_los_hechos_nombran_el_problema_sin_rutas_ni_valores(tmp_path) -> None:
    facts, alerts = day_facts([mini_repo(tmp_path, "sano"), _con_secreto(tmp_path)])
    assert alerts == ["roto: 1 × dato sensible o secreto en claro"]
    assert alerts[0] in facts
    assert "ghp_" not in facts and str(tmp_path) not in facts and "config.py" not in facts


def test_las_advertencias_salen_de_la_corrida_y_no_del_modelo(tmp_path) -> None:
    stub = StubProvider(
        text='{"date": "2026-09-30", "summary": "hoy", "tasks": [], "watch": ["accesos expuestos"]}'
    )
    digest = run_fleet_bot(
        [mini_repo(tmp_path, "sano")], inner_provider=stub, store=tmp_path / "s.json", clock=FakeClock()
    )
    linea = digest.results[2].detail
    assert linea == "hoy (watch: —)"
    assert "Problemas encontrados: ninguno" in stub.last_request.messages[-1]["content"]


def test_el_reintento_del_digest_usa_hechos_reales(tmp_path) -> None:
    repos, store, clock = [_con_secreto(tmp_path)], tmp_path / "s.json", FakeClock()
    run_fleet_bot(repos, inner_provider=StubProvider(text="no es json"), store=store, clock=clock)
    stub = StubProvider()
    digest = run_fleet_bot(repos, inner_provider=stub, store=store, clock=clock)
    assert digest.results[2].status == "ok"
    assert "roto: 1 × dato sensible" in digest.results[2].detail
    assert "roto: 1 × dato sensible" in stub.last_request.messages[-1]["content"]


def test_el_judge_evoluciona_el_dataset_completo(tmp_path) -> None:
    dataset = EvalDataset.from_jsonl(DEFAULT_DATASET)
    stub = StubProvider()
    client = build_client(stub)["client"]
    out = run_evalset(dataset, judge_for(client), mode="full", threshold=1.0)
    assert out.total == 3
    assert out.passed == 3