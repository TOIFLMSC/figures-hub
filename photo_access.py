"""Read-only check of FH-PHOTO-01 model availability. No image or inference requests."""
from pathlib import Path
import sys
import httpx

if __name__ == '__main__':
    sys.path.insert(0, str(Path(__file__).resolve().parent))
import photo_key

MODELS = {'Luna': 'gpt-6-luna', 'Terra': 'gpt-6.1-terra', 'Sol': 'gpt-6.2-sol'}


def available():
    with httpx.Client(trust_env=False, follow_redirects=False, timeout=15) as client:
        r = client.get('https://api.openai.com/v1/models',
                       headers={'Authorization': 'Bearer ' + photo_key.read()})
        if r.status_code != 200:
            return r.status_code, []
        ids = {item['id'] for item in r.json()['data']}
        return 200, [name for name, ident in MODELS.items() if ident in ids]


if __name__ == '__main__':
    try:
        code, models = available()
    except httpx.TransportError as exc:
        print('Network error:', type(exc).__name__)
        sys.exit(2)
    except (OSError, ValueError, KeyError, TypeError):
        print('Cannot open user vault or parse model list.')
        sys.exit(3)
    print('GET models HTTP', code, 'available', models)
    sys.exit(0 if code == 200 and set(models) == set(MODELS) else 1)
