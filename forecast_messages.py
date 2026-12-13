"""Draft forecast messages from numeric results calculated by the application."""
import os

from integrations import llm_provider, model


def draft(audience, evidence, facts, options):
    opener = options[0]
    source = 'Template'
    provider = llm_provider()
    if provider:
        try:
            response = model(dict(
                task='Choose the best opener for this forecast message. Return JSON with an opener copied exactly from the options.',
                audience=audience, forecast=evidence, options=options,
            ))
            if not isinstance(response, dict) or response.get('opener') not in options:
                raise ValueError('Invalid forecast draft.')
            opener = response['opener']
            source = provider['name']
        except (OSError, ValueError, TypeError, KeyError, IndexError):
            source = f"Template · {provider['name']} unavailable or returned an invalid response"
    return dict(message='\n\n'.join([opener, *facts]), source=source)


def trainee_message(rows, review):
    if not rows:
        raise ValueError('No training targets for this trainee on the review date.')
    courses = [
        dict(course=row['title'], target=row['hours'], completed=row['actual'],
             forecast=row['forecast'], gap=row['gap']) for row in rows
    ]
    at_risk = any(course['gap'] > 0 for course in courses)
    options = (
        ['Your training forecast shows a possible shortfall.',
         'You may need more training time to meet all your annual targets.']
        if at_risk else
        ['Your current forecast meets your annual training targets.',
         'Based on your current forecast, you are on track for the year.']
    )
    facts = [f"Moirai year-end outlook as of {review}:"]
    facts.extend(
        f"{course['course']}: {course['completed']:g} h completed, "
        f"{course['forecast']:g} h projected against a {course['target']:g} h target. "
        f"Projected shortfall: {course['gap']:g} h."
        for course in courses
    )
    facts.append(
        'Review your training calendar and ask your trainer about available sessions.'
        if at_risk else 'Check your training calendar for upcoming sessions.'
    )
    result = draft('trainee', courses, facts, options)
    result['trainee'] = rows[0]['name']
    return result


def moirai_message(comparison):
    weeks = comparison['weeks']
    totals = {
        key: round(sum(week[key] for week in weeks), 2)
        for key in ('booked_hours', 'baseline_hours', 'moirai_hours')
    }
    facts = [
        f"Four-week team outlook from {comparison['date']} ({comparison['variant']} Moirai): "
        f"{totals['booked_hours']:g} h booked, {totals['baseline_hours']:g} h projected by "
        f"the rolling baseline, and {totals['moirai_hours']:g} h projected by Moirai.",
        'Weekly attendance estimates (P10 / P50 / P90):\n' + '\n'.join(
            f"{week['start']}: {week['p10']:.0%} / {week['p50']:.0%} / {week['p90']:.0%}"
            for week in weeks
        ),
        'Review weeks with booked training and a low median attendance forecast.',
    ]
    return draft('training coordinator', dict(totals=totals, weeks=weeks), facts, [
        'Here is the team’s attendance outlook for the next four weeks.',
        'The next four weeks of training have an updated attendance forecast.',
    ])
