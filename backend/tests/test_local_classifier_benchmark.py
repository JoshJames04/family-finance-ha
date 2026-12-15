"""Synthetic chronological holdout, runnable on an isolated HA host with pytest -s."""
import time
import tracemalloc
from datetime import date

from app.domain.local_classifier import Example, PayeeClassifier, evaluate


def test_synthetic_holdout() -> None:
    # Ordered synthetic history followed by later purchases, including previously
    # unseen merchants, conflicting labels and a payee with only one example.
    training = [(f"{brand} branch {i % 40}", category)
                for i in range(1000)
                for brand, category in (("Greenleaf", 1), ("Petrolco", 2), ("Coffeehouse", 3))]
    training += [("Rare merchant", 4), ("Ambiguous", 1), ("Ambiguous", 2)]
    cohorts = {
        "familiar": [("Greenleaf branch 0", 1), ("Petrolco branch 0", 2)],
        "unfamiliar": [("Greenleaf village", 1), ("Unknown kiosk", 4)],
        "sparse": [("Rare merchant", 4)],
        "ambiguous": [("Ambiguous", 1)],
    }
    tracemalloc.start()
    start = time.perf_counter()
    model = PayeeClassifier(training)
    trained = time.perf_counter()
    # Time only inference; exclude printing and cohort scoring from the measurement.
    cases = [payee for examples in cohorts.values() for payee, _ in examples]
    repeats = 100
    for _ in range(repeats):
        for payee in cases:
            model.predict(payee)
    inference = time.perf_counter() - trained
    peak = tracemalloc.get_traced_memory()[1]
    tracemalloc.stop()
    for name, examples in cohorts.items():
        predictions = [(model.predict(payee), label) for payee, label in examples]
        proposed = [(guess, label) for guess, label in predictions if guess is not None]
        correct = sum(guess == label for guess, label in proposed)
        print(f"{name}: correct={correct}, suggested={len(proposed)}, total={len(examples)}")
        assert correct == len(proposed)
        assert len(proposed) == {"familiar": 2, "unfamiliar": 1, "sparse": 0, "ambiguous": 0}[name]
    print(f"training_ms={(trained - start) * 1000:.2f}"
          f" inference_us_per_row={inference * 1_000_000 / (len(cases) * repeats):.2f}"
          f" peak_python_bytes={peak}")


def test_holdout_keeps_later_corrections_and_same_day_out_of_training() -> None:
    def day(n: int) -> date:
        return date(2025, 1, n)

    examples = [Example("Cafe North", 1, day(1), day(1)),
                Example("Cafe West", 1, day(2), day(2)),
                Example("Rail One", 2, day(1), day(6)),
                Example("Rail Two", 2, day(2), day(7)),
                Example("Cafe East", 1, day(5), day(6)),
                Example("Rail Three", 2, day(5), day(6))]
    results, eligible = evaluate(examples)
    assert not eligible
    assert results["all"] == {"total": 2, "suggested": 1, "correct": 1}
    assert results["unfamiliar_payees"] == results["all"]
    assert results["sparse_categories"] == {"total": 1, "suggested": 0, "correct": 0}


if __name__ == "__main__":
    test_synthetic_holdout()
