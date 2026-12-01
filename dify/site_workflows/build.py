"""Build the customer's DSL 0.6.0 A/B applications from current contracts."""
import argparse
from pathlib import Path
import yaml
from dify.negotiation_v22.build import build as build_contract

# The site's existing Dify model; a different site passes --provider/--model.
SITE_PROVIDER = 'langgenius/openai_api_compatible/openai_api_compatible'
SITE_MODEL = 'DeepSeek-V4'


def build(stage, *, provider=SITE_PROVIDER, model=SITE_MODEL):
    document=build_contract(stage,version='1.17.1',provider=provider,model=model)
    document['version']='0.6.0'
    return document


if __name__=='__main__':
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--provider',default=SITE_PROVIDER)
    parser.add_argument('--model',default=SITE_MODEL)
    args=parser.parse_args()
    for stage in ('analysis','reply'):
        Path(__file__).with_name(stage+'.yml').write_text(
            yaml.safe_dump(build(stage,provider=args.provider,model=args.model),allow_unicode=True,sort_keys=False),encoding='utf8')
