"""Content for the "Why a logger" and "Loggers in the cases" pages.

Every rule here was read at the linked primary text on 2026-12-05 (the US regulation and the
European Commission's Q&A); the claims and insurance points come from sources already used on the
Real cases page. Where no rule was found, the page says so instead of implying one.
"""

RULES = [
    {
        "id": "us-fda-21-cfr-1-908",
        "area": "Food transport, United States",
        "title": "FDA Sanitary Transportation rule, 21 CFR 1.908",
        "says": "A shipper of food that needs temperature control must specify an operating "
                "temperature to the carrier in writing, including any pre-cooling. If the shipper "
                "or receiver asks, the carrier must demonstrate that it kept to that temperature, "
                "\"such as the carrier presenting measurements of the ambient temperature upon "
                "loading and unloading or time/temperature data taken during the shipment\".",
        "logger": "Time and temperature data taken during the shipment is the evidence the rule "
                  "itself names. Without a logger there is nothing to present.",
        "sources": [("21 CFR 1.908, Cornell Legal Information Institute",
                     "https://www.law.cornell.edu/cfr/text/21/1.908")],
    },
    {
        "id": "eu-gdp-medicines",
        "area": "Medicines distribution, European Union",
        "title": "EU Good Distribution Practice guidelines (2013/C 343/01)",
        "says": "The European Commission's Q&A on the guidelines: storage temperature limits "
                "\"need to be respected for each stage of transport during the whole transport "
                "chain\". Even a manufacturer's agreement to a 6-hour excursion does not allow "
                "a deviation.",
        "logger": "Showing that every stage stayed within limits needs a continuous record, not "
                  "a reading at the start and the end.",
        "sources": [("European Commission, Q&A on the GDP guidelines",
                     "https://ec.europa.eu/health/system/files/2016-11/2014-04_qas__0.pdf")],
    },
    {
        "id": "montreal-convention",
        "area": "Air cargo claims, India and the UAE",
        "title": "Montreal Convention 1999 (Articles 18 and 31)",
        "says": "Damage must be complained of in writing within 14 days of receipt. The airline "
                "escapes liability if it proves the damage came from the goods' own nature or "
                "from packing by others. In Wealmoor v KLM (2025) the claim succeeded because "
                "condition at acceptance was agreed and a logger placed each warm spell on a leg.",
        "logger": "A logger trace that places the warm spell on the airline's leg is what defeats "
                  "the \"it arrived warm because of the goods\" defence.",
        "sources": [("India's Carriage by Air (Amendment) Act 2009 (Convention text)",
                     "https://prsindia.org/files/bills_acts/acts_parliament/2009/the-carriage-by-air-(amendment)-act,-2009.pdf"),
                    ("Wealmoor v KLM [2025] EWHC 1706 (Comm)",
                     "https://caselaw.nationalarchives.gov.uk/ewhc/comm/2025/1706")],
    },
    {
        "id": "cargo-insurance",
        "area": "Cargo insurance",
        "title": "Frozen-food insurance clauses",
        "says": "Standard frozen-food cover pays only after a refrigeration breakdown of at "
                "least 24 consecutive hours; one Zurich/Maersk policy shortens this to 12 hours.",
        "logger": "Whether the policy pays at all depends on how long the failure lasted, and "
                  "only a timed record proves that.",
        "sources": [("Zurich/Maersk frozen food policy wording (2022)",
                     "https://edge.sitecorecloud.io/zurichinsur6934-zwpcorp-prod-ae5e/media/project/zurich/dotcom/products-and-services/docs/zurich-maersk-germany-single-shipment-policy-frozen-food-0522-wording.pdf")],
    },
    {
        "id": "carrier-insurers",
        "area": "Carriers' insurers",
        "title": "Britannia P&I guidance on refrigerated cargo claims",
        "says": "Carriers' insurers advise that \"evidence is key to refuting a claim\", and to "
                "consider making \"shipper's data logger information inadmissible as evidence of "
                "product abuse\".",
        "logger": "A logger is necessary but not enough: an unsigned shipper logger is the first "
                  "thing the other side attacks. ColdProof's logger signs every reading.",
        "sources": [("Britannia P&I, refrigerated container cargo claims",
                     "https://britanniapandi.com/en_gb/guidance/refrigerated-container-cargo-claims/")],
    },
]

GAP_NOTE = ("We did not find a rule that, by itself, requires a data logger for chilled seafood "
            "flown from India. For that trade the need comes from buyers' contracts, from "
            "insurers, and from the claims law above.")

# Per Real cases entry: was a logger or temperature recorder part of the evidence, and what did
# it decide? Keyed by the case id in app/web/cases.py. "not stated" means our source does not say.
LOGGER_IN_CASES = {
    "danish-contrast-medium-2025": ("yes", "Loggers showed 24 days below -2 °C. The court treated "
                                    "that as a presumption of damage, even though sampled vials "
                                    "looked fine."),
    "wealmoor-v-klm-2025": ("yes", "A logger placed each warm spell on a leg in KLM's care. The "
                            "one stop with no temperature record, Amsterdam, was a gap in the "
                            "story."),
    "danish-pharma-alarms-2019": ("yes", "Timed trailer temperatures and alarm times decided "
                                  "whether the liability limit held."),
    "zweibrucken-pharma-2019": ("yes", "The trailer reported its temperature every 15 minutes; a "
                                "16-hour gap in that data did not help the carrier."),
    "volcafe-v-csav-2018": ("not stated", "The case turned on the carrier's records of its own "
                            "packing practice, which it could not prove."),
    "eli-lilly-v-dhl-2010": ("yes", "Temperature recorders showed 7 of 8 containers had been "
                             "below freezing, so the damage was undisputed."),
    "ups-v-american-2009": ("not stated", "The dispute was about whether the damage notice was "
                            "sent in time, not about the temperature trace."),
}
