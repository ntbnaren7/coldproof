"""Real cases about temperature-damaged cargo, for the "Real cases" page.

Every fact here was read at the named source on 2026-12-05. `source_kind` says how close that
source is to the court: "judgment" (the court's own text), "government" (a prosecutor's or
court's own release), "law firm" (a lawyer's summary of the judgment), "news" or
"trade press". Amounts are as the source states them; nothing is estimated.
"""

CASES = [
    {
        "id": "danish-contrast-medium-2025",
        "title": "Contrast medium frozen for 24 days",
        "court": "Danish Maritime and Commercial High Court",
        "date": "4 September 2025",
        "year": 2025,
        "mode": "Sea",
        "cargo": "5,924 cartons of medical contrast medium, sale price USD 1,042,000",
        "route": "Shanghai to Los Angeles, booked with a freight forwarder, carried by a container line",
        "what_happened": [
            "The product had to stay between 15 and 25 °C, with at most four hours at 0 to -2 °C.",
            "The container was set to 21 °F instead of 21 °C.",
            "Loggers recorded temperatures below -2 °C for 24 days, down to -6.0 °C.",
            "An expert found no visible damage in 50 sampled vials, but could not rule out damage "
            "to the rest without destructive testing.",
        ],
        "outcome": "The forwarder was held liable.",
        "outcome_kind": "carrier liable",
        "amount": "Cargo value USD 1,042,000 (award not stated in the source)",
        "lesson": "A temperature failure created a presumption of damage, even though sampled "
                  "vials looked fine. The carrier could not blame the shipper for not checking "
                  "the container's setting.",
        "coldproof": "The record that decided it was the logger trace. ColdProof signs that trace "
                     "and ties it to each handover, so both sides see the same readings.",
        "sources": [("WSCO law firm summary, 15 Sep 2025",
                     "https://www.wsco.dk/news/new-judgment-on-liability-for-temperature-damage-to-pharmaceutical-products")],
        "source_kind": "law firm",
    },
    {
        "id": "wealmoor-v-klm-2025",
        "title": "Wealmoor v KLM: asparagus left warm on the ramp",
        "court": "High Court of England and Wales (Commercial Court), [2025] EWHC 1706 (Comm)",
        "date": "11 July 2025",
        "year": 2025,
        "mode": "Air",
        "cargo": "500 boxes of fresh asparagus on KLM's 2 to 8 °C service",
        "route": "Lima to London Heathrow, re-routed via Quito, Miami and Amsterdam",
        "what_happened": [
            "Pallets were accepted at 4.7 to 6.5 °C, and both sides agreed their condition at "
            "acceptance.",
            "A logger showed about 20 °C during loading, about two hours parked in 21 to 25 °C "
            "heat, and the hold doors open for two hours at Quito.",
            "Experts agreed on 7 h 29 min above range before cruise. Storage temperatures in "
            "Amsterdam were never recorded.",
            "Pulp temperatures on survey were 18.5 to 34.5 °C; the cargo was rotting.",
        ],
        "outcome": "KLM was held liable under the Montreal Convention.",
        "outcome_kind": "carrier liable",
        "amount": "GBP 18,442 awarded, after a three-day trial",
        "lesson": "KLM's defences (the produce's own nature, and the packing) failed because "
                  "condition at acceptance was agreed and the logger placed each warm spell on a "
                  "specific leg. The court also held that a damaging \"event\" need not be "
                  "unusual: switching refrigeration off counted.",
        "coldproof": "The two things that won this case, agreed condition at acceptance and a "
                     "leg-by-leg trace, are what ColdProof records at every handover. Here they "
                     "took a High Court trial to establish.",
        "sources": [("Judgment, National Archives",
                     "https://caselaw.nationalarchives.gov.uk/ewhc/comm/2025/1706"),
                    ("Hill Dickinson summary, Jul 2025",
                     "https://www.hilldickinson.com/our-view/articles/court-upholds-claim-for-damage-to-perishable-cargo/")],
        "source_kind": "judgment",
    },
    {
        "id": "danish-pharma-alarms-2019",
        "title": "Medicines warmed after ignored alarms",
        "court": "Danish Maritime and Commercial Court, case BS-9991/2017-SHR",
        "date": "25 November 2019",
        "year": 2019,
        "mode": "Road (CMR)",
        "cargo": "Pharmaceuticals in a two-compartment trailer, one compartment at 2 to 8 °C",
        "route": "Supplier to a Danish parallel importer's store in Germany",
        "what_happened": [
            "First trip: an IT fault stopped the cooling with no alarm. The compartment passed "
            "8 °C at 4:40 pm and was at 11.4 °C when the driver's rest ended. Claim: "
            "EUR 238,331.04.",
            "Second trip: alarms at 9:42, 9:46 and 9:51 am were ignored; the compartment reached "
            "21.4 °C.",
        ],
        "outcome": "First trip: the carrier could limit its liability to 1,541 SDR. Second trip: "
                   "gross negligence, so no limit applied.",
        "outcome_kind": "split",
        "amount": "First claim EUR 238,331.04, limited to 1,541 SDR",
        "lesson": "Exact timestamps decided whether the liability limit held. Ignoring alarms "
                  "turned a capped claim into an uncapped one.",
        "coldproof": "Every ColdProof reading and scan carries a signed time, so when a "
                     "temperature went out of range is not a matter of opinion.",
        "sources": [("WSCO law firm summary, 8 Jan 2020",
                     "https://www.wsco.dk/news/temperature-deviation-and-gross-negligence-under-cmr")],
        "source_kind": "law firm",
    },
    {
        "id": "zweibrucken-pharma-2019",
        "title": "Medicines at 13.5 °C after a 16-hour data gap",
        "court": "Higher Regional Court (OLG) Zweibrücken, Germany",
        "date": "Reported 14 October 2019",
        "year": 2019,
        "mode": "Road (CMR)",
        "cargo": "Pharmaceuticals to be kept at 5 °C or below",
        "route": "Bulgaria to Germany, via Hungary, the Czech Republic and Italy",
        "what_happened": [
            "The trailer reported its temperature every 15 minutes, but the transmission broke "
            "off for more than 16 hours.",
            "The temperature rose to 13.5 °C and some medicines were unusable.",
        ],
        "outcome": "The carrier had to cover the shipper's loss in full; gross negligence meant "
                   "the CMR limit did not apply.",
        "outcome_kind": "carrier liable",
        "amount": "About EUR 11,000 of medicines",
        "lesson": "The carrier had to check the temperature at loading and regularly in transit. "
                  "Losing the data did not help it.",
        "coldproof": "ColdProof's gap rule works the same way: a gap of more than 15 minutes "
                     "counts as out of range, against whoever bears that leg.",
        "sources": [("trans.info, 14 Oct 2019",
                     "https://trans.info/en/they-did-not-ensure-the-correct-transport-temperature-they-have-lost-in-court-and-will-pay-dearly-for-the-cargo-damaged-162888")],
        "source_kind": "trade press",
    },
    {
        "id": "volcafe-v-csav-2018",
        "title": "Volcafe v CSAV: coffee spoiled by condensation",
        "court": "UK Supreme Court, [2018] UKSC 61",
        "date": "5 December 2018",
        "year": 2018,
        "mode": "Sea",
        "cargo": "Nine consignments of bagged green coffee in unventilated containers",
        "route": "Buenaventura (Colombia) to Bremen",
        "what_happened": [
            "Coffee absorbs moisture. Shipped from a warm climate to a cool one, it produced "
            "condensation, and bags in 18 containers were water-damaged.",
            "The carrier said the damage came from the cargo's own nature.",
        ],
        "outcome": "The cargo owners won.",
        "outcome_kind": "carrier liable",
        "amount": "Not stated in the source",
        "lesson": "Once damage is shown, the carrier bears the burden of proving it took proper "
                  "care. It lost because it could not prove the container-lining practice it "
                  "relied on.",
        "coldproof": "Disputes like this are won by whoever has records. ColdProof makes those "
                     "records shared and signed instead of one side's word.",
        "sources": [("Judgment, National Archives",
                     "https://caselaw.nationalarchives.gov.uk/uksc/2018/61")],
        "source_kind": "judgment",
    },
    {
        "id": "eli-lilly-v-dhl-2010",
        "title": "Eli Lilly v DHL: USD 10 million of insulin frozen in Munich",
        "court": "US Court of Appeals, 11th Circuit, No. 09-12725",
        "date": "23 August 2010",
        "year": 2010,
        "mode": "Air",
        "cargo": "Insulin and growth hormone in 8 temperature-controlled containers",
        "route": "Fegersheim (France) to Indiana via Munich, flown by Lufthansa on DHL air waybills",
        "what_happened": [
            "The waybills said to refrigerate at 8 °C and avoid freezing.",
            "At Munich airport the containers were left outside in sub-freezing temperatures, "
            "which the court records as \"admitted human error by Lufthansa personnel\".",
            "Recorders showed 7 of the 8 containers had been exposed to sub-freezing temperatures.",
        ],
        "outcome": "Liability was upheld, but the appeal court held that the Montreal Convention "
                   "limit per kilogram applied, because no value had been declared.",
        "outcome_kind": "capped",
        "amount": "USD 10,251,432.50 claimed; insurers had paid USD 9,000,000; liability limited "
                  "to 17 SDR per kg (the limit at the time)",
        "lesson": "The evidence of what happened was undisputed. The money was decided by the "
                  "liability limit, since the boxes were marked \"no value declared\".",
        "coldproof": "Evidence does not lift the cap; only a value declared at handover does. "
                     "What evidence decides is whether, and against whom, a claim succeeds.",
        "sources": [("11th Circuit opinion, FindLaw",
                     "https://caselaw.findlaw.com/court/us-11th-circuit/1535929.html")],
        "source_kind": "judgment",
    },
    {
        "id": "ups-v-american-2009",
        "title": "UPS v American Airlines: fish oil and a disputed notice",
        "court": "US District Court, Northern District of Illinois, No. 08 C 2130",
        "date": "14 August 2009",
        "year": 2009,
        "mode": "Air",
        "cargo": "80 drums of fish oil for Abbott Laboratories",
        "route": "Tokyo Narita to Chicago O'Hare",
        "what_happened": [
            "The air waybill said \"Keep cool/must be in cooler upon arrival\", while a Narita "
            "stamp said refrigeration was not guaranteed.",
            "At O'Hare the drums were not refrigerated. Abbott rejected the shipment as spoiled.",
            "UPS wrote on 1 May 2006 that the product, worth more than USD 80,000, had been "
            "refused. The airline argued the notice was inadequate.",
        ],
        "outcome": "The court found the notice timely but refused summary judgment for either "
                   "side, so the dispute went on to trial.",
        "outcome_kind": "unresolved",
        "amount": "More than USD 80,000 claimed",
        "lesson": "Under the Montreal Convention a damage complaint must reach the carrier within "
                  "14 days, or no claim can be brought. Years later, the parties were still "
                  "arguing over what had been sent and when.",
        "coldproof": "ColdProof's claim card counts down the 14 days and keeps the exact notice "
                     "sent, with its time, so there is nothing to argue about later.",
        "sources": [("FreightWaves, 24 Sep 2009",
                     "https://www.freightwaves.com/news/the-fish-oil-that-got-away")],
        "source_kind": "trade press",
    },
]

# Deliberate fraud or manipulation around cold or tracked cargo. `status` keeps convictions and
# mere charges apart: a charge is an allegation, never proof.
FRAUD = [
    {
        "id": "nj-refrigerated-claims-2018",
        "title": "Refrigerated cargo claims that never happened",
        "where": "New Jersey Superior Court, Middlesex County",
        "date": "Sentenced 23 April 2018",
        "status": "Convicted",
        "what": "A trucking-company owner filed more than a dozen insurance claims between 2012 "
                "and 2017 for refrigerated cargo (fruit, vegetables, frozen cakes) said to have "
                "spoiled in transit. He backed them with fabricated invoices and falsified "
                "documents; the cargo \"never existed or had not been damaged or destroyed\".",
        "money": "More than USD 1.2 million claimed; nine years in prison; USD 1,286,911 "
                 "restitution to two insurers",
        "why": "The whole failure was paperwork. A record signed by the logger, with live scans "
               "at each handover, leaves no invoice to invent.",
        "sources": [("New Jersey Attorney General, sentence, 23 Apr 2018",
                     "https://nj.gov/oag/newsreleases18/pr20180423a.html"),
                    ("New Jersey Attorney General, charges, 21 Jul 2017",
                     "https://nj.gov/oag/newsreleases17/pr20170721c.html")],
        "source_kind": "government",
    },
    {
        "id": "wisconsin-vaccine-2021",
        "title": "Vaccine taken out of the fridge on purpose",
        "where": "US federal court, Wisconsin",
        "date": "Sentenced 8 June 2021",
        "status": "Convicted",
        "what": "A hospital pharmacist admitted removing Moderna COVID-19 vaccine doses from a "
                "refrigerator for hours. More than 500 doses were ruined.",
        "money": "Three years in prison",
        "why": "A person inside the chain broke it deliberately. Only a temperature record of the "
               "product itself shows a gap like that.",
        "sources": [("PBS NewsHour / Associated Press, 8 Jun 2021",
                     "https://www.pbs.org/newshour/health/ex-wisconsin-pharmacist-gets-prison-for-ruining-covid-19-vaccine-doses")],
        "source_kind": "news",
    },
    {
        "id": "sdny-cargo-ring-2026",
        "title": "USD 10 million of freight taken by posing as carriers",
        "where": "US Attorney, Southern District of New York",
        "date": "Indictment unsealed 30 June 2026",
        "status": "Charged, not proven",
        "what": "Eight people are charged with stealing at least USD 10 million of freight since "
                "March 2023, including meat, fish and eggs, by impersonating legitimate carriers "
                "and booking loads.",
        "money": "At least USD 10 million alleged",
        "why": "Who really holds the goods can be faked on paper. A scan tied to an approved place "
               "and a code signed by the logger is much harder to fake.",
        "sources": [("Land Line, Jul 2026", "https://landline.media/eight-charged-in-cargo-theft-bust/")],
        "source_kind": "trade press",
    },
    {
        "id": "ma-hacked-carrier-email-2026",
        "title": "Snow crab loads booked through hacked carrier email",
        "where": "US District Court, Massachusetts",
        "date": "Charged 2026, thefts in 2025",
        "status": "Charged, not proven",
        "what": "Prosecutors allege a co-conspirator broke into three trucking carriers' email "
                "accounts to book loads under their names. Stolen shipments included snow crab, "
                "blueberries and cologne.",
        "money": "Not stated in the source used",
        "why": "An email can be forged; a handover signed into the logger's chain at an approved "
               "place cannot be booked from someone else's inbox.",
        "sources": [("TT News, 2026", "https://www.ttnews.com/articles/truck-driver-email-theft")],
        "source_kind": "trade press",
    },
]

# Others who tried to fix trust in shipping data.
TRADELENS = {
    "title": "TradeLens: IBM and Maersk, 2018 to 2023",
    "what": "Launched in 2018 as a blockchain platform to digitise global supply chains, "
            "developed by IBM and Maersk. In November 2022 they announced it would shut down by "
            "the end of the first quarter of 2023. Maersk's explanation: \"while we successfully "
            "developed a viable platform, the need for full global industry collaboration has "
            "not been achieved\", so it never reached commercial viability.",
    "lesson": "Our reading: a platform that needs a whole industry to join before it is useful "
              "struggles to be adopted. ColdProof needs only the two parties to one shipment, "
              "uses the airline's existing records, and pays its way per shipment.",
    "sources": [("The Register, 30 Nov 2022, quoting Maersk",
                 "https://www.theregister.com/2022/11/30/ibm_and_maersk_tradelens_shutdown/"),
                ("Maersk announcement, 29 Nov 2022",
                 "https://www.maersk.com/news/articles/2022/11/29/maersk-and-ibm-to-discontinue-tradelens")],
}

PRECEDENTS = [
    {
        "title": "Albacora v Westcott & Laurance Line (House of Lords, 1966)",
        "text": "Fish carried without refrigeration spoiled when bacteria became active in the "
                "heat. Whether the cargo had an \"inherent vice\" depends on the service the "
                "contract called for. Both Volcafe and Wealmoor rely on it.",
    },
    {
        "title": "Winchester Fruit v American Airlines (England, 2002)",
        "text": "Peaches and nectarines damaged by heat. The court read the carrier's liability "
                "narrowly, which made such claims harder. Wealmoor (2025) held that reading was "
                "wrong.",
    },
]

PATTERNS = [
    ("Condition at handover decides who pays",
     "Wealmoor won because condition at acceptance was agreed and the trace placed each warm "
     "spell on a leg. Volcafe's carrier lost because it could not prove its own practice."),
    ("Deadlines and limits decide how much",
     "A complaint must reach the airline within 14 days. Without a declared value, a "
     "USD 10 million insulin loss was limited per kilogram."),
    ("Timestamps decide whether a limit holds",
     "Ignored alarms and lost data turned capped claims into uncapped ones in Denmark and "
     "Germany."),
]
