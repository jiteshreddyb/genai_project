"""Fine-tune the pretrained Moirai 2.0 output head on synthetic attendance."""
import argparse
from datetime import date
import json
import math
import os
from pathlib import Path
import random
import tempfile
from contextlib import closing

from engine import connect
from moirai_forecast import (
    CONTEXT, HORIZON, MODEL_ID, WEEK, attendance_weeks, forecast_tensors, load_forecaster, predict_rates,
)


def split_windows(weeks, validation_weeks=8, test_weeks=8):
    """Hold out whole chronological target intervals. Histories use only earlier weeks."""
    if min(validation_weeks, test_weeks) < HORIZON:
        raise ValueError(f'Validation and test segments each need at least {HORIZON} weeks.')
    validation_start = len(weeks) - validation_weeks - test_weeks
    test_start = len(weeks) - test_weeks
    if validation_start < CONTEXT + HORIZON:
        raise ValueError('Insufficient history for the training, validation and test windows.')

    def make(start, stop, stride):
        result = []
        for index in range(start, stop - HORIZON + 1, stride):
            history = weeks[index-CONTEXT:index]
            labels = weeks[index:index+HORIZON]
            if sum(week.observed > 0 for week in history) >= 4 and any(week.observed for week in labels):
                result.append((history, labels))
        return result

    train = make(CONTEXT, validation_start, 1)
    validation = make(validation_start, test_start, HORIZON)
    test = make(test_start, len(weeks), HORIZON)
    if not (train and validation and test):
        raise ValueError('Each split needs at least one window with observed attendance.')
    return train, validation, test, weeks[test_start].start


def batch_rates(batch):
    return [[week.rate for week in history] for history, _ in batch]


def batch_loss(model, batch):
    import torch

    predictions = forecast_tensors(model, batch_rates(batch))
    labels = torch.as_tensor([[week.rate for week in future] for _, future in batch],
                             device=predictions.device, dtype=predictions.dtype)
    observed = torch.isfinite(labels)
    errors = labels.masked_fill(~observed, 0).unsqueeze(1) - predictions
    levels = predictions.new_tensor(model.module.quantile_levels).view(1, -1, 1)
    losses = torch.maximum(levels * errors, (levels - 1) * errors)
    return losses.masked_fill(~observed.unsqueeze(1), 0).sum() / (observed.sum() * levels.numel())


def measure(windows, medians):
    errors = []
    hour_errors = []
    for (_, future), predictions in zip(windows, medians):
        for week, value in zip(future, predictions):
            if week.observed:
                errors.append(abs(week.rate - value))
                hour_errors.append(abs(week.completed_hours - week.observed_hours * value))
    return dict(observed_weeks=len(errors), attendance_mae=round(sum(errors)/len(errors), 5),
                completed_hours_mae=round(sum(hour_errors)/len(hour_errors), 3))


def baseline_rates(windows):
    predictions = []
    for history, _ in windows:
        recent = history[-13:]
        rate = (sum(week.present for week in recent) + 2) / (sum(week.observed for week in recent) + 3)
        predictions.append([rate] * HORIZON)
    return predictions


def save_head(path, state, trained_through, report):
    from safetensors.torch import save_file

    path.parent.mkdir(parents=True, exist_ok=True)
    metadata = dict(model_id=MODEL_ID, context=str(CONTEXT), horizon=str(HORIZON),
                    trained_through=trained_through.isoformat(), evaluation=json.dumps(report))
    # Temporary file is on the destination filesystem so replacing an existing head is atomic.
    with tempfile.TemporaryDirectory(dir=path.parent) as directory:
        stage = Path(directory) / 'head.safetensors'
        save_file(state, str(stage), metadata=metadata)
        os.replace(stage, path)


def tune(weeks, *, epochs, batch_size, learning_rate, seed, device,
         validation_weeks=8, test_weeks=8):
    train, validation, test, trained_through = split_windows(weeks, validation_weeks, test_weeks)
    model = load_forecaster(device=device)
    import torch

    torch.manual_seed(seed)
    rng = random.Random(seed)
    test_context = batch_rates(test)
    zero_shot = measure(test, [row[1] for row in predict_rates(model, test_context)])
    for parameter in model.parameters():
        parameter.requires_grad_(False)
    for parameter in model.module.out_proj.parameters():
        parameter.requires_grad_(True)
    head = model.module.out_proj
    optimizer = torch.optim.AdamW(head.parameters(), lr=learning_rate)
    best_state, best_epoch, best_loss = None, 0, math.inf
    for epoch in range(1, epochs + 1):
        shuffled = rng.sample(train, len(train))
        head.train()
        for i in range(0, len(shuffled), batch_size):
            optimizer.zero_grad(set_to_none=True)
            loss = batch_loss(model, shuffled[i:i+batch_size])
            if not torch.isfinite(loss):
                raise RuntimeError('Non-finite loss during fine-tuning.')
            loss.backward()
            torch.nn.utils.clip_grad_norm_(head.parameters(), 1.0)
            optimizer.step()
        head.eval()
        with torch.no_grad():
            validation_loss = batch_loss(model, validation).item()
        if not math.isfinite(validation_loss):
            raise RuntimeError('Non-finite validation loss.')
        print(f'Epoch {epoch}/{epochs} | validation pinball loss {validation_loss:.5f}', flush=True)
        if validation_loss < best_loss:
            best_state = {name: value.detach().cpu().clone().contiguous() for name, value in head.state_dict().items()}
            best_epoch, best_loss = epoch, validation_loss
    head.load_state_dict(best_state)
    tuned = measure(test, [row[1] for row in predict_rates(model, test_context)])
    report = dict(train_windows=len(train), validation_windows=len(validation), test_windows=len(test),
                  best_epoch=best_epoch, validation_pinball_loss=round(best_loss, 6),
                  training_targets_from=train[0][1][0].start.isoformat(),
                  validation_targets_from=validation[0][1][0].start.isoformat(),
                  test_targets_from=test[0][1][0].start.isoformat(),
                  test_targets_until=(test[-1][1][-1].start + WEEK).isoformat(),
                  baseline=measure(test, baseline_rates(test)), zero_shot=zero_shot, fine_tuned=tuned)
    return best_state, trained_through, report


def main():
    root = Path(__file__).resolve().parent
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--db', type=Path, default=root/'dual_vae_scenario.sqlite')
    parser.add_argument('--snapshot', type=date.fromisoformat, default=date(2026, 11, 26))
    parser.add_argument('--output', type=Path, default=root/'moirai_checkpoints'/'attendance.safetensors')
    parser.add_argument('--epochs', type=int, default=12)
    parser.add_argument('--batch-size', type=int, default=8)
    parser.add_argument('--learning-rate', type=float, default=1e-4)
    parser.add_argument('--validation-weeks', type=int, default=8)
    parser.add_argument('--test-weeks', type=int, default=8)
    parser.add_argument('--seed', type=int, default=42)
    parser.add_argument('--device', choices=('cpu', 'cuda'), default='cpu')
    args = parser.parse_args()
    if not args.db.is_file():
        parser.error('Database does not exist.')
    if min(args.epochs, args.batch_size) < 1 or not math.isfinite(args.learning_rate) or args.learning_rate <= 0:
        parser.error('Specify positive epochs, batch size and learning rate.')
    if args.output.suffix != '.safetensors' or args.output.exists():
        parser.error('Choose a new .safetensors output path.')
    try:
        with closing(connect(args.db)) as db:
            weeks = attendance_weeks(db, args.snapshot)
        head, trained_through, report = tune(
            weeks, epochs=args.epochs, batch_size=args.batch_size, learning_rate=args.learning_rate,
            seed=args.seed, device=args.device, validation_weeks=args.validation_weeks, test_weeks=args.test_weeks,
        )
        save_head(args.output, head, trained_through, report)
    except (ValueError, RuntimeError, OSError) as err:
        parser.exit(1, f'{err}\n')
    print(json.dumps(report, indent=2))
    print(f'Saved fine-tuned head to {args.output}')


if __name__ == '__main__':
    main()
