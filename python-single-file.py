
import os
import time
import json
import re
import math
import hashlib
from typing import List, Dict, Any, Optional
import requests
import yaml

# Configuration

OPENCORP_KEY = "oc_api_12345abc6789"
CLEARBIT_KEY = "cb_live_a1b2c3d4e5"
HUNTER_KEY = "hunter_abcdef123456"

HEADERS = {"User-Agent": "ProspectSearchAgent/1.0 (+https://example)"}

def normalize_name(name: str) -> str:
    """Simple normalization for dedupe."""
    return re.sub(r'[^a-z0-9]', '', name.lower())

def domain_from_url(url: Optional[str]) -> Optional[str]:
    if not url:
        return None
    m = re.search(r'([^/:]+\.[a-z]{2,})', url)
    return m.group(1).lower() if m else None

def score_between_0_1(x: float) -> float:
    return max(0.0, min(1.0, x))

def compact(obj):
    return json.loads(json.dumps(obj, default=str))

# API 

class OpenCorporatesAdapter:
    """
    Uses OpenCorporates company search: GET /companies/search
    Docs: https://api.opencorporates.com/documentation/API-Reference
    """
    base = "https://api.opencorporates.com/v0.4"

    def __init__(self, api_key: str = ""):
        self.api_key = api_key

    def search_companies(self, keywords: List[str], country: str = "US", per_page: int = 50) -> List[Dict[str,Any]]:
        """Search companies by keyword. Returns list of company dicts (raw)."""
        q = " ".join(keywords)
        params = {"q": q, "per_page": per_page}
        if self.api_key:
            params["api_token"] = self.api_key
        url = f"{self.base}/companies/search"
        r = requests.get(url, params=params, headers=HEADERS, timeout=20)
        r.raise_for_status()
        data = r.json()
        companies = []
        hits = data.get("results", {}).get("companies", [])
        for h in hits:
            c = h.get("company", {})
            # Normalize minimal fields
            companies.append({
                "name": c.get("name"),
                "incorporation_country": c.get("jurisdiction_code"),
                "company_number": c.get("company_number"),
                "registered_address": c.get("registered_address"),
                "current_status": c.get("current_status"),
                "opencorporates_url": c.get("opencorporates_url"),
                "source_raw": c
            })
        return companies

class ClearbitAdapter:
    """
    Clearbit Company Enrichment + Name->domain endpoints.
    Docs: https://clearbit.com/docs
    """
    company_url = "https://company.clearbit.com/v2/companies/find?domain={domain}"
    name_to_domain = "https://company.clearbit.com/v2/companies/find?name={name}"  # fallback

    def __init__(self, api_key: str = ""):
        self.api_key = api_key
        self.auth = (self.api_key, "")

    def enrich_by_domain(self, domain: str) -> Optional[Dict[str,Any]]:
        if not self.api_key:
            return None
        url = f"https://company.clearbit.com/v2/companies/find?domain={domain}"
        r = requests.get(url, auth=self.auth, headers=HEADERS, timeout=15)
        if r.status_code == 404:
            return None
        r.raise_for_status()
        return r.json()

    def name_to_domain_lookup(self, name: str) -> Optional[Dict[str,Any]]:
        if not self.api_key:
            return None
        # Clearbit historically had "Name to Domain" — some accounts have endpoints or different paths.
        url = f"https://company.clearbit.com/v2/companies/find?name={requests.utils.quote(name)}"
        r = requests.get(url, auth=self.auth, headers=HEADERS, timeout=15)
        if r.status_code == 404:
            return None
        r.raise_for_status()
        return r.json()

class HunterAdapter:
    """
    Hunter Email Finder + Domain Search
    Docs: https://hunter.io/api-documentation
    """
    base = "https://api.hunter.io/v2"

    def __init__(self, api_key: str = ""):
        self.api_key = api_key

    def domain_search(self, domain: str, limit: int = 10) -> List[Dict[str,Any]]:
        if not self.api_key:
            return []
        url = f"{self.base}/domain-search"
        params = {"domain": domain, "api_key": self.api_key, "limit": limit}
        r = requests.get(url, params=params, timeout=15, headers=HEADERS)
        r.raise_for_status()
        data = r.json()
        return data.get("data", {}).get("emails", [])

    def email_finder(self, first_name: str, last_name: str, domain: str) -> Optional[Dict[str,Any]]:
        if not self.api_key:
            return None
        url = f"{self.base}/email-finder"
        params = {"first_name": first_name, "last_name": last_name, "domain": domain, "api_key": self.api_key}
        r = requests.get(url, params=params, timeout=12, headers=HEADERS)
        r.raise_for_status()
        return r.json().get("data")

# ----------------------------
# ProspectSearchAgent core
# ----------------------------
class ProspectSearchAgent:
    def __init__(self, icp: Dict[str,Any], adapters: Dict[str,Any]):
        self.icp = icp
        self.adapters = adapters
        self.results = []  

    def run(self) -> List[Dict[str,Any]]:
        """Main pipeline."""
        print("[*] Starting search pipeline")
        companies = self._company_discovery()
        print(f"[*] Discovered {len(companies)} companies (raw)")
        enriched = self._enrich_companies(companies)
        merged = self._merge_and_dedupe(enriched)
        scored = [self._score_company(c) for c in merged]
        print(f"[*] Final output count: {len(scored)}")
        return scored

    def _company_discovery(self) -> List[Dict[str,Any]]:
        """Use OpenCorporates (and optionally other discovery adapters)"""
        keywords = self.icp.get("keywords", [])
        geo = self.icp.get("geography", ["USA"])
        oc = self.adapters.get("opencorporates")
        companies = []
        if oc:
            try:
                print("[*] Querying OpenCorporates...")
                companies = oc.search_companies(keywords=keywords, country=geo[0], per_page=50)
            except Exception as e:
                print("[!] OpenCorporates error:", e)
        
        return companies

    def _enrich_companies(self, companies: List[Dict[str,Any]]) -> List[Dict[str,Any]]:
        cb = self.adapters.get("clearbit")
        hu = self.adapters.get("hunter")
        enriched = []
        for c in companies:
            name = c.get("name") or ""
            
            clearbit_info = None
            domain = None
            try:
                if cb and cb.api_key:
                    print(f"[*] Clearbit: looking up name -> domain for '{name}'")
                    clearbit_info = cb.name_to_domain_lookup(name)
                    if clearbit_info:
                        domain = clearbit_info.get("domain") or domain_from_url(clearbit_info.get("domain"))
            except Exception as e:
                # Clearbit name->domain may not always return; we can continue
                print("[!] Clearbit name->domain error:", e)
                clearbit_info = None

            
            if not domain:
                domain = domain_from_url(c.get("opencorporates_url"))

            # Enrich by domain if we have it
            domain_enrich = None
            if domain and cb and cb.api_key:
                try:
                    print(f"[*] Clearbit: enriching domain {domain}")
                    domain_enrich = cb.enrich_by_domain(domain)
                except Exception as e:
                    print("[!] Clearbit domain enrich error:", e)
                    domain_enrich = None

            # Hunter domain search for contacts
            contacts = []
            if domain and hu and hu.api_key:
                try:
                    print(f"[*] Hunter: domain search for {domain}")
                    emails = hu.domain_search(domain, limit=10)
                    for e in emails:
                        contacts.append({
                            "name": e.get("first_name") and e.get("last_name") and f"{e.get('first_name')} {e.get('last_name')}" or None,
                            "first_name": e.get("first_name"),
                            "last_name": e.get("last_name"),
                            "title": e.get("position"),
                            "email": e.get("value"),
                            "confidence_email": e.get("confidence"),
                            "source": "hunter",
                            "hunter_raw": e
                        })
                except Exception as e:
                    print("[!] Hunter domain search error:", e)

            record = {
                "company_name": name,
                "opencorporates": c,
                "clearbit_name_lookup": clearbit_info,
                "clearbit_domain_enrich": domain_enrich,
                "domain": domain,
                "contacts": contacts,
                "sources": ["opencorporates"] + (["clearbit"] if (clearbit_info or domain_enrich) else []) + (["hunter"] if contacts else [])
            }
            enriched.append(record)
            # polite rate-limiting
            time.sleep(0.5)
        return enriched

    def _merge_and_dedupe(self, enriched: List[Dict[str,Any]]) -> List[Dict[str,Any]]:
        """Combine records that refer to same company (by domain or normalized name)."""
        buckets = {}
        for e in enriched:
            domain = e.get("domain")
            name = e.get("company_name") or e.get("opencorporates", {}).get("name", "")
            key = domain.lower() if domain else normalize_name(name)
            if not key:
                # create a hash fallback
                key = hashlib.sha1((name or "").encode()).hexdigest()[:12]
            if key not in buckets:
                buckets[key] = {
                    "company_name": name,
                    "domain": domain,
                    "sources": set(e.get("sources", [])),
                    "opencorporates": e.get("opencorporates"),
                    "clearbit_domain_enrich": e.get("clearbit_domain_enrich"),
                    "contacts": list(e.get("contacts", []))
                }
            else:
                # Merge
                b = buckets[key]
                if not b.get("domain") and e.get("domain"):
                    b["domain"] = e.get("domain")
                b["sources"].update(e.get("sources", []))
                # prefer more complete opencorporates
                if not b.get("opencorporates") and e.get("opencorporates"):
                    b["opencorporates"] = e.get("opencorporates")
                if e.get("clearbit_domain_enrich"):
                    b["clearbit_domain_enrich"] = e.get("clearbit_domain_enrich")
                # merge contacts dedupe by email
                existing_emails = set([c.get("email") for c in b["contacts"] if c.get("email")])
                for c in e.get("contacts", []):
                    if c.get("email") and c.get("email") in existing_emails:
                        continue
                    b["contacts"].append(c)
                    if c.get("email"):
                        existing_emails.add(c.get("email"))
        # finalize
        out = []
        for k,v in buckets.items():
            v["sources"] = sorted(list(v["sources"]))
            out.append(v)
        return out

    def _score_company(self, rec: Dict[str,Any]) -> Dict[str,Any]:
        """
        Simple heuristic confidence scoring:
        - base on number of sources (more sources -> higher)
        - presence of domain, revenue or employee_count from Clearbit -> bump
        - verified email / high confidence email -> bump
        """
        score = 0.2
        sources = rec.get("sources", [])
        score += 0.15 * (len(sources)-1)  # more sources incremental

        cb = rec.get("clearbit_domain_enrich") or {}
        # firmographics
        revenue = cb.get("metrics", {}).get("annual_revenue") or cb.get("estimatedAnnualRevenue") or cb.get("alexa", {}).get("rank")
        employees = cb.get("metrics", {}).get("employees")
        if revenue:
            score += 0.18
        if employees:
            score += 0.12

        
        signals = {"recent_hiring": False, "new_funding": False}
        desc = ""
        if rec.get("opencorporates"):
            desc = str(rec["opencorporates"].get("source", ""))
        if 'hiring' in desc.lower() or 'we are hiring' in desc.lower():
            signals["recent_hiring"] = True
            score += 0.1

        # contacts quality
        contacts = rec.get("contacts", [])
        if contacts:
            score += 0.15
            
            for c in contacts:
                conf = c.get("confidence_email") or 0
                if conf and conf >= 80:
                    score += 0.1
                    break

        # cap the score
        final = score_between_0_1(score)
        
        out = {
            "company_name": rec.get("company_name"),
            "domain": rec.get("domain"),
            "revenue": cb.get("metrics", {}).get("annual_revenue") if cb else None,
            "employee_count": cb.get("metrics", {}).get("employees") if cb else None,
            "industry": cb.get("category", {}).get("sector") if cb else None,
            "funding_stage": cb.get("metrics", {}).get("raised") if cb else None,
            "contacts": [{
                "name": c.get("name"),
                "title": c.get("title"),
                "email": c.get("email"),
                "confidence_email": c.get("confidence_email"),
                "linkedin": c.get("hunter_raw", {}).get("linkedin") if c.get("hunter_raw") else None,
                "source": c.get("source")
            } for c in contacts],
            "signals": signals,
            "source": rec.get("sources", []),
            "confidence": round(final, 3)
        }
        return compact(out)



# CLI-friendly runner

def load_icp_from_file(path: str) -> Dict[str,Any]:
    with open(path, "r", encoding="utf8") as f:
        if path.endswith(".yaml") or path.endswith(".yml"):
            return yaml.safe_load(f)
        else:
            return json.load(f)

def main(icp_path: str):
    icp = load_icp_from_file(icp_path)
    adapters = {
        "opencorporates": OpenCorporatesAdapter(api_key=OPENCORP_KEY),
        "clearbit": ClearbitAdapter(api_key=CLEARBIT_KEY),
        "hunter": HunterAdapter(api_key=HUNTER_KEY)
    }
    agent = ProspectSearchAgent(icp, adapters)
    out = agent.run()
    print(json.dumps(out, indent=2))

if __name__ == "__main__":
    import sys
    if len(sys.argv) < 2:
        print("Usage: python prospect_agent.py <icp.json|icp.yaml>")
        sys.exit(1)
    main(sys.argv[1])

