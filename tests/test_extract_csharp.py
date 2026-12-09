"""C# symbol extraction: types, members, qualified names and anchor survival."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from mira.index.anchors import anchor_from_symbol
from mira.index.extract import extract_symbols, find_symbol_by_name, mask_csharp
from mira.index.local import index_checkout
from mira.index.store import IndexStore

INVOICE = """\
using System;

namespace Acme.Billing;

/// <summary>An invoice. A } in a doc comment is not a brace.</summary>
[Serializable]
public sealed partial class Invoice<T> : IEntity where T : class, new()
{
    private readonly Func<int, int> _scale = x =>
    {
        return Compute(x);
    };
    private const string Format = "{0} }}";

    public string Name { get; set; } = "a{";
    public int Count => _lines.Count;
    public decimal Total
    {
        get { return _total; }
        set { _total = value; }
    }

    public Invoice(int capacity) : base()
    {
        // public void Commented() {
    }

    [Fact] public void Tagged() { }

    public async Task<Dictionary<string, int>> TotalAsync<TKey>(int x) where TKey : notnull
    {
        var label = $"{lookup["k"]} {{";
        if (x > 0) { return null; }
        return await Load(x);
    }

    public int Add(int a, int b) => a + b;

    public record Line(string Sku, int Quantity);

    internal readonly record struct Money(decimal Amount)
    {
        public override string ToString() => $"{Amount}";
    }

    private enum State { Open, Closed }
}

public interface IRepository<T>
{
    Task<T?> GetAsync(int id);
    IEnumerable<T> All { get; }
}

file static class Helpers
{
    public static (int, string) Pair() => (1, "x");
}
"""


def _by_qualified(source: str) -> dict[str, object]:
    return {s.qualified_name or s.name: s for s in extract_symbols(source, "csharp")}


@pytest.mark.parametrize("language", ["csharp", "cs"])
def test_both_language_ids_extract(language: str) -> None:
    assert extract_symbols(INVOICE, language)


def test_types_and_members_are_qualified_with_file_scoped_namespace() -> None:
    symbols = _by_qualified(INVOICE)
    expected = {
        "Acme.Billing": "namespace",
        "Acme.Billing.Invoice": "class",
        "Acme.Billing.Invoice.Name": "property",
        "Acme.Billing.Invoice.Count": "property",
        "Acme.Billing.Invoice.Total": "property",
        "Acme.Billing.Invoice.Invoice": "method",
        "Acme.Billing.Invoice.Tagged": "method",
        "Acme.Billing.Invoice.TotalAsync": "method",
        "Acme.Billing.Invoice.Add": "method",
        "Acme.Billing.Invoice.Line": "record",
        "Acme.Billing.Invoice.Money": "record",
        "Acme.Billing.Invoice.Money.ToString": "method",
        "Acme.Billing.Invoice.State": "enum",
        "Acme.Billing.IRepository": "interface",
        "Acme.Billing.IRepository.GetAsync": "method",
        "Acme.Billing.IRepository.All": "property",
        "Acme.Billing.Helpers": "class",
        "Acme.Billing.Helpers.Pair": "method",
    }
    assert {name: s.kind for name, s in symbols.items()} == expected


def test_comments_strings_and_field_initializers_do_not_create_symbols() -> None:
    names = {s.name for s in extract_symbols(INVOICE, "csharp")}
    assert "Commented" not in names
    assert "Compute" not in names
    assert "_scale" not in names
    assert "Format" not in names


def test_spans_cover_bodies() -> None:
    symbols = _by_qualified(INVOICE)
    total_async = symbols["Acme.Billing.Invoice.TotalAsync"]
    assert total_async.source.splitlines()[0].strip().startswith("public async Task")
    assert total_async.source.rstrip().endswith("}")
    assert "await Load(x)" in total_async.source
    invoice = symbols["Acme.Billing.Invoice"]
    assert invoice.source.splitlines()[-1] == "}"
    assert "private enum State" in invoice.source
    assert (
        symbols["Acme.Billing.Invoice.Line"].start_line
        == symbols["Acme.Billing.Invoice.Line"].end_line
    )


def test_block_namespaces_and_nested_types() -> None:
    source = """\
namespace Acme.Shop
{
    namespace Orders
    {
        internal abstract class Order
        {
            protected abstract Task<bool> SubmitAsync();

            public sealed class Item
            {
                public int Quantity { get; init; }
            }
        }
    }

    public struct Point
    {
        public Point(int x) { X = x; }
        public int X { get; }
    }
}

public class Global
{
    public void Run()
    {
    }
}
"""
    symbols = _by_qualified(source)
    assert symbols["Acme.Shop"].kind == "namespace"
    assert symbols["Acme.Shop.Orders"].kind == "namespace"
    assert symbols["Acme.Shop.Orders.Order.SubmitAsync"].kind == "method"
    assert symbols["Acme.Shop.Orders.Order.Item.Quantity"].kind == "property"
    assert symbols["Acme.Shop.Point"].kind == "struct"
    assert symbols["Acme.Shop.Point.Point"].kind == "method"
    # Top-level types outside a namespace follow the other extractors: no
    # qualified name for the type, Type.Member for its members.
    assert symbols["Global"].qualified_name == ""
    assert symbols["Global.Run"].qualified_name == "Global.Run"


def test_find_symbol_by_qualified_or_bare_name() -> None:
    by_qualified = find_symbol_by_name(INVOICE, "csharp", "Acme.Billing.Invoice.TotalAsync")
    assert by_qualified is not None and by_qualified.name == "TotalAsync"
    assert find_symbol_by_name(INVOICE, "csharp", "Pair") is not None


def test_mask_keeps_offsets_and_blanks_literals() -> None:
    source = 'var a = "x}{";\nvar b = @"multi\n""line}";\nvar c = \'}\'; /* { */ // }\n'
    masked = mask_csharp(source)
    assert len(masked) == len(source)
    assert masked.count("\n") == source.count("\n")
    assert "{" not in masked and "}" not in masked
    raw = 'var r = """\n  { not code }\n  """;\nclass A { }\n'
    assert mask_csharp(raw).count("{") == 1


# ── index-repos on a C# fixture repository ──


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(repo), *args], check=True, capture_output=True, text=True
    ).stdout.strip()


def _commit(repo: Path, name: str, content: str, message: str) -> None:
    path = repo / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content)
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", message)


@pytest.fixture
def csharp_repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.delenv("DATABASE_URL", raising=False)
    repo = tmp_path / "fixture"
    repo.mkdir()
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.email", "anchors@example.com")
    _git(repo, "config", "user.name", "Anchors")
    return repo


_SERVICE = """\
namespace Acme.Billing;

public partial class InvoiceService
{
    public async Task<decimal> CalculateTotalAsync(Invoice invoice)
    {
        var subtotal = invoice.Lines.Sum(line => line.Price * line.Quantity);
        var tax = subtotal * 0.2m;
        return await Task.FromResult(subtotal + tax);
    }
}
"""


def _symbol(store: IndexStore, qualified: str):
    return next(s for s in store.list_indexed_symbols() if s.qualified_name == qualified)


def test_index_repos_records_qualified_fingerprinted_csharp_symbols(
    csharp_repo: Path, tmp_path: Path
) -> None:
    _commit(csharp_repo, "src/InvoiceService.cs", _SERVICE, "add")
    store = IndexStore(str(tmp_path / "idx.db"))
    try:
        index_checkout("acme", "fixture", csharp_repo, store)
        method = _symbol(store, "Acme.Billing.InvoiceService.CalculateTotalAsync")
        assert method.name == "CalculateTotalAsync"
        assert method.body_fingerprint
        assert _symbol(store, "Acme.Billing.InvoiceService").body_fingerprint
    finally:
        store.close()


def test_csharp_anchor_survives_file_and_symbol_rename(csharp_repo: Path, tmp_path: Path) -> None:
    _commit(csharp_repo, "src/InvoiceService.cs", _SERVICE, "add")
    store = IndexStore(str(tmp_path / "idx.db"))
    try:
        first = index_checkout("acme", "fixture", csharp_repo, store).commit
        symbol = _symbol(store, "Acme.Billing.InvoiceService.CalculateTotalAsync")
        anchor = anchor_from_symbol(symbol, commit=first)
        store.insert_anchor(anchor)

        # Move the file, then rename the method in place.
        (csharp_repo / "src" / "Billing").mkdir()
        _git(csharp_repo, "mv", "src/InvoiceService.cs", "src/Billing/Invoices.cs")
        _git(csharp_repo, "commit", "-m", "move")
        index_checkout("acme", "fixture", csharp_repo, store)
        moved = store.get_anchor(anchor.id)
        assert moved is not None
        assert moved.resolution_status == "resolved"
        assert moved.path == "src/Billing/Invoices.cs"

        renamed = _SERVICE.replace("CalculateTotalAsync", "ComputeTotalAsync")
        _commit(csharp_repo, "src/Billing/Invoices.cs", renamed, "rename")
        index_checkout("acme", "fixture", csharp_repo, store)
        saved = store.get_anchor(anchor.id)
        assert saved is not None
        assert saved.resolution_status == "resolved"
        assert saved.path == "src/Billing/Invoices.cs"
        assert saved.qualified_name == "Acme.Billing.InvoiceService.ComputeTotalAsync"
    finally:
        store.close()
