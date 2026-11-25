"""
Despesas do mês: alimentação, combustível/frete, ferramentas/EPI, hospedagem, outros.

A alimentação pode ser calculada automaticamente, igual à aba "Alimentação"
da planilha: em cada dia com apontamento, conta as pessoas que trabalharam
(+ mensalistas ativos) e multiplica pelo valor por pessoa/dia.
"""
from datetime import date
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel
from sqlalchemy import func
from sqlalchemy.orm import Session

from app.auth import get_usuario_atual
from app.models import Apontamento, Config, Despesa, Eletricista, Obra, get_db

router = APIRouter(prefix="/despesas", tags=["despesas"])

CATEGORIAS = {
    "alimentacao": "Alimentação",
    "combustivel": "Combustível / Frete",
    "ferramentas": "Ferramentas / EPI",
    "hospedagem": "Hospedagem / Deslocamento",
    "outros": "Outros",
}


def _intervalo(ano: int, mes: int):
    return date(ano, mes, 1), date(ano + (mes == 12), mes % 12 + 1, 1)


def _ser(d: Despesa, obras: dict) -> dict:
    return {
        "id": d.id, "data": d.data.isoformat(), "categoria": d.categoria,
        "categoria_nome": CATEGORIAS.get(d.categoria, d.categoria),
        "valor": d.valor, "descricao": d.descricao, "pessoas": d.pessoas,
        "obra_id": d.obra_id, "obra_nome": obras.get(d.obra_id) if d.obra_id else None,
        "automatica": bool(d.automatica),
    }


def _obras(db: Session) -> dict:
    return dict(db.query(Obra.id, Obra.nome).all())


class DespesaSchema(BaseModel):
    data: date
    categoria: str
    valor: float
    descricao: Optional[str] = None
    pessoas: Optional[int] = None
    obra_id: Optional[int] = None
    automatica: bool = False      # usado pela importação da planilha


def _validar(data: DespesaSchema):
    if data.categoria not in CATEGORIAS:
        raise HTTPException(400, "Categoria inválida")
    if data.valor <= 0:
        raise HTTPException(400, "Informe um valor maior que zero")


@router.get("/categorias")
def categorias(_=Depends(get_usuario_atual)):
    return [{"id": k, "nome": v} for k, v in CATEGORIAS.items()]


@router.get("/")
def listar(
    ano: int, mes: int = Query(..., ge=1, le=12),
    db: Session = Depends(get_db), _=Depends(get_usuario_atual),
):
    ini, fim = _intervalo(ano, mes)
    ds = (db.query(Despesa).filter(Despesa.data >= ini, Despesa.data < fim)
          .order_by(Despesa.data.desc(), Despesa.id.desc()).all())
    obras = _obras(db)
    por_cat = {k: 0.0 for k in CATEGORIAS}
    for d in ds:
        por_cat[d.categoria] = por_cat.get(d.categoria, 0.0) + d.valor
    alim = [d for d in ds if d.categoria == "alimentacao"]
    return {
        "despesas": [_ser(d, obras) for d in ds],
        "por_categoria": [{"id": k, "nome": CATEGORIAS.get(k, k), "valor": round(v, 2)} for k, v in por_cat.items()],
        "total": round(sum(por_cat.values()), 2),
        "alimentacao": {
            "dias": len({d.data for d in alim}),
            "refeicoes": sum(d.pessoas or 0 for d in alim),
            "total": round(por_cat["alimentacao"], 2),
        },
    }


@router.post("/")
def criar(data: DespesaSchema, db: Session = Depends(get_db), _=Depends(get_usuario_atual)):
    _validar(data)
    d = Despesa(**data.model_dump())
    db.add(d)
    db.commit()
    db.refresh(d)
    return _ser(d, _obras(db))


@router.put("/{id}")
def editar(id: int, data: DespesaSchema, db: Session = Depends(get_db), _=Depends(get_usuario_atual)):
    d = db.get(Despesa, id)
    if not d:
        raise HTTPException(404, "Despesa não encontrada")
    _validar(data)
    for k, v in data.model_dump(exclude={"automatica"}).items():
        setattr(d, k, v)
    d.automatica = False          # editada à mão: o recálculo automático não mexe mais nela
    db.commit()
    db.refresh(d)
    return _ser(d, _obras(db))


@router.delete("/{id}")
def excluir(id: int, db: Session = Depends(get_db), _=Depends(get_usuario_atual)):
    d = db.get(Despesa, id)
    if not d:
        raise HTTPException(404, "Despesa não encontrada")
    db.delete(d)
    db.commit()
    return {"ok": True}


# ── Alimentação automática: configuração + recálculo por dia ───────────────
def config_alimentacao(db: Session) -> dict:
    def g(k):
        c = db.get(Config, k)
        return c.valor if c else None
    valor = g("alim_valor")
    if valor is None:   # primeira vez: usa o valor do último cálculo feito
        ult = (db.query(Despesa).filter(Despesa.categoria == "alimentacao", Despesa.automatica == True,  # noqa: E712
                                        Despesa.pessoas > 0).order_by(Despesa.data.desc()).first())
        valor = round(ult.valor / ult.pessoas, 2) if ult else 20.0
    return {"automatica": g("alim_auto") != "0", "valor_pessoa": float(valor),
            "incluir_mensalistas": g("alim_mensalistas") != "0"}


def recalcular_alimentacao_dias(db: Session, dias) -> None:
    """Chamado sempre que uma diária é lançada, corrigida ou apagada.
    Refaz a alimentação automática só desses dias; dia lançado/editado à mão não é tocado."""
    dias = {d for d in dias if d}
    if not dias:
        return
    cfg = config_alimentacao(db)
    if not cfg["automatica"]:
        return
    mensalistas = set()
    if cfg["incluir_mensalistas"]:
        mensalistas = {e.id for e in db.query(Eletricista).filter(
            Eletricista.tipo_contrato == "Mensalista", Eletricista.status == "Ativo").all()}
    for dia in dias:
        manual = db.query(Despesa.id).filter(Despesa.categoria == "alimentacao", Despesa.data == dia,
                                             Despesa.automatica == False).first()  # noqa: E712
        if manual:
            continue
        db.query(Despesa).filter(Despesa.categoria == "alimentacao", Despesa.data == dia,
                                 Despesa.automatica == True).delete(synchronize_session=False)  # noqa: E712
        quem = {e for (e,) in db.query(Apontamento.eletricista_id).filter(Apontamento.data == dia).distinct().all()}
        if not quem:
            continue
        n = len(quem | mensalistas)
        db.add(Despesa(data=dia, categoria="alimentacao", valor=round(n * cfg["valor_pessoa"], 2), pessoas=n,
                       descricao=f"{n} pessoa(s) × R$ " + f"{cfg['valor_pessoa']:.2f}".replace(".", ","),
                       automatica=True))
    db.commit()


def recalcular_alimentacao_seguro(db: Session, dias) -> None:
    """Versão que nunca atrapalha o lançamento da diária se algo der errado."""
    try:
        recalcular_alimentacao_dias(db, dias)
    except Exception:
        db.rollback()


@router.get("/alimentacao/config")
def ver_config(db: Session = Depends(get_db), _=Depends(get_usuario_atual)):
    return config_alimentacao(db)


class ConfigAlimentacao(BaseModel):
    automatica: bool = True
    valor_pessoa: float = 20.0
    incluir_mensalistas: bool = True


@router.put("/alimentacao/config")
def salvar_config(data: ConfigAlimentacao, db: Session = Depends(get_db), _=Depends(get_usuario_atual)):
    if data.valor_pessoa <= 0:
        raise HTTPException(400, "Informe o valor por pessoa")
    db.merge(Config(chave="alim_auto", valor="1" if data.automatica else "0"))
    db.merge(Config(chave="alim_valor", valor=f"{data.valor_pessoa:.2f}"))
    db.merge(Config(chave="alim_mensalistas", valor="1" if data.incluir_mensalistas else "0"))
    db.commit()
    return config_alimentacao(db)


class CalculoAlimentacao(BaseModel):
    ano: int
    mes: int
    valor_pessoa: float = 20.0
    incluir_mensalistas: bool = True


@router.post("/alimentacao/calcular")
def calcular_alimentacao(data: CalculoAlimentacao, db: Session = Depends(get_db), _=Depends(get_usuario_atual)):
    """Recalcula a alimentação do mês pelos apontamentos.
    Substitui só os dias calculados automaticamente; dias lançados/editados à mão ficam."""
    if not 1 <= data.mes <= 12 or data.valor_pessoa <= 0:
        raise HTTPException(400, "Mês ou valor por pessoa inválido")
    # o valor usado vira o padrão do cálculo automático
    db.merge(Config(chave="alim_valor", valor=f"{data.valor_pessoa:.2f}"))
    db.merge(Config(chave="alim_mensalistas", valor="1" if data.incluir_mensalistas else "0"))
    ini, fim = _intervalo(data.ano, data.mes)

    pessoas_dia = {}
    for dia, eid in (db.query(Apontamento.data, Apontamento.eletricista_id)
                     .filter(Apontamento.data >= ini, Apontamento.data < fim).distinct().all()):
        pessoas_dia.setdefault(dia, set()).add(eid)

    mensalistas = []
    if data.incluir_mensalistas:
        mensalistas = [e.id for e in db.query(Eletricista).filter(
            Eletricista.tipo_contrato == "Mensalista", Eletricista.status == "Ativo").all()]

    manuais = {d for (d,) in db.query(Despesa.data).filter(
        Despesa.categoria == "alimentacao", Despesa.automatica == False,  # noqa: E712
        Despesa.data >= ini, Despesa.data < fim).all()}

    db.query(Despesa).filter(
        Despesa.categoria == "alimentacao", Despesa.automatica == True,  # noqa: E712
        Despesa.data >= ini, Despesa.data < fim).delete()

    total = 0.0
    dias = 0
    for dia in sorted(pessoas_dia):
        if dia in manuais:
            continue
        n = len(pessoas_dia[dia] | set(mensalistas))
        valor = round(n * data.valor_pessoa, 2)
        db.add(Despesa(data=dia, categoria="alimentacao", valor=valor, pessoas=n,
                       descricao=f"{n} pessoa(s) × R$ " + f"{data.valor_pessoa:.2f}".replace(".", ","), automatica=True))
        total += valor
        dias += 1
    db.commit()
    return {"dias": dias, "dias_manuais_mantidos": len(manuais), "total": round(total, 2)}


def total_despesas_mes(db: Session, ano: int, mes: int) -> dict:
    """Usado pelo dashboard."""
    ini, fim = _intervalo(ano, mes)
    linhas = (db.query(Despesa.categoria, func.sum(Despesa.valor))
              .filter(Despesa.data >= ini, Despesa.data < fim)
              .group_by(Despesa.categoria).all())
    por_cat = {k: round(float(v or 0), 2) for k, v in linhas}
    return {"alimentacao": por_cat.get("alimentacao", 0.0),
            "outros": round(sum(v for k, v in por_cat.items() if k != "alimentacao"), 2),
            "total": round(sum(por_cat.values()), 2)}
