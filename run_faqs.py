"""Record the clinic's approval of drafted FAQs. Drafts are in data/faq-review.md.

python run_faqs.py --list
python run_faqs.py --approve https://shambhavewellness.org/service/aba-therapy --by "Name at the clinic"

Approved FAQs go into the next website pull request (run_sitefix.py). Nothing is published from here.
"""
import argparse

from seo import faqs
from seo.store import today, write_text


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--list", action="store_true")
    ap.add_argument("--approve", metavar="URL", nargs="+")
    ap.add_argument("--by", default="", help="person at the clinic who approved the wording")
    args = ap.parse_args()
    data = faqs.load()
    if args.approve:
        for url in args.approve:
            faqs.approve(data, url, args.by, today())
            print("Approved", url)
        faqs.save(data)
        write_text("faq-review.md", faqs.review_md(data))
    for url in faqs.waiting(data):
        print("Waiting ", url)


if __name__ == "__main__":
    main()
