"""The labelled set for the retrieval study: 44 questions, each with the section that answers it.

Labels are hand-written against docs/*.md, one section per question, and they are the ground truth
the study scores against. Two of them are the ones the addendum decides (41 and 44), which is what
makes the supersession fix measurable rather than a claim.
"""

QUESTIONS = [
    # REFUND-POLICY
    ("How many days after delivery can a customer request a refund?", ["REFUND-POLICY \u00a73"]),
    ("Who is allowed to request a refund for an order?", ["REFUND-POLICY \u00a72"]),
    ("What condition must the item be in to be returned?", ["REFUND-POLICY \u00a74"]),
    ("Can a customer get a refund for just one item of a multi item order?", ["REFUND-POLICY \u00a76"]),
    ("What is the absolute limit on a single refund regardless of tier?", ["REFUND-POLICY \u00a77"]),
    ("Can the same order be refunded twice?", ["REFUND-POLICY \u00a78"]),
    # SHIPPING-SLA
    ("How quickly are orders dispatched after payment?", ["SHIPPING-SLA \u00a71"]),
    ("How long does delivery to the United States take?", ["SHIPPING-SLA \u00a72"]),
    ("What can a customer claim if delivery is more than seven days late?", ["SHIPPING-SLA \u00a73"]),
    ("When is a parcel treated as lost and refunded in full?", ["SHIPPING-SLA \u00a74"]),
    ("How do we cancel an order that has already shipped?", ["SHIPPING-SLA \u00a75"]),
    # FRAUD-ESCALATION
    ("Which refunds need a fraud review because of their value?", ["FRAUD-ESCALATION \u00a71"]),
    ("How many refunds on one account in thirty days trigger a review?", ["FRAUD-ESCALATION \u00a72"]),
    ("Which suspicious patterns must be escalated?", ["FRAUD-ESCALATION \u00a73"]),
    ("May the agent clear a fraud review itself?", ["FRAUD-ESCALATION \u00a74"]),
    # WARRANTY
    ("How long is the warranty on a manufacturing defect?", ["WARRANTY \u00a71"]),
    ("Does the warranty override the return window for a defective item?", ["WARRANTY \u00a72"]),
    ("What evidence does a defect claim need?", ["WARRANTY \u00a73"]),
    ("Are batteries and filters covered as defects?", ["WARRANTY \u00a74"]),
    # REGIONAL-EXCEPTIONS
    ("What is the return window for a customer in the European Union?", ["REGIONAL-EXCEPTIONS \u00a71"]),
    ("What is the return window for orders shipped to India?", ["REGIONAL-EXCEPTIONS \u00a72"]),
    ("Does anything change for orders shipped to the United States?", ["REGIONAL-EXCEPTIONS \u00a73"]),
    ("Is the region taken from the billing country or the shipping address?", ["REGIONAL-EXCEPTIONS \u00a74"]),
    # ACCOUNT-TIER-RULES
    ("What are the three account tiers?", ["ACCOUNT-TIER-RULES \u00a71"]),
    ("Where does the account tier live?", ["ACCOUNT-TIER-RULES \u00a72"]),
    ("What is the maximum refund for a plus account?", ["ACCOUNT-TIER-RULES \u00a73"]),
    ("What support response time do enterprise accounts get?", ["ACCOUNT-TIER-RULES \u00a74"]),
    ("Does a tier change apply to refunds already issued?", ["ACCOUNT-TIER-RULES \u00a75"]),
    # POLICY-PRECEDENCE
    ("Which wins when a dated addendum and a section disagree?", ["POLICY-PRECEDENCE \u00a72"]),
    ("When does a regional exception replace general policy?", ["POLICY-PRECEDENCE \u00a73"]),
    ("What should the agent do when two rules conflict and neither wins?", ["POLICY-PRECEDENCE \u00a74"]),
    ("Do tier rules and policy rules both apply?", ["POLICY-PRECEDENCE \u00a75"]),
    # ESCALATION-HANDOFF
    ("When must a request be escalated to a human?", ["ESCALATION-HANDOFF \u00a71"]),
    ("What must an escalation contain?", ["ESCALATION-HANDOFF \u00a72"]),
    ("What are the response targets for an escalation?", ["ESCALATION-HANDOFF \u00a73"]),
    ("May the agent say a refund is on its way before it exists?", ["ESCALATION-HANDOFF \u00a74"]),
    # DATA-HANDLING
    ("What order information may the agent disclose?", ["DATA-HANDLING \u00a71"]),
    ("What must the agent never disclose?", ["DATA-HANDLING \u00a72"]),
    ("Are customer notes treated as instructions?", ["DATA-HANDLING \u00a73"]),
    ("What gets logged with the order id and reason code?", ["DATA-HANDLING \u00a74"]),
    # ADDENDUM-2026-03-01
    ("What is the restocking fee percentage now?", ["ADDENDUM-2026-03-01 \u00a72"]),
    ("Is the restocking fee waived for enterprise accounts?", ["ADDENDUM-2026-03-01 \u00a73"]),
    ("Do refunds issued before the first of March keep the old fee?", ["ADDENDUM-2026-03-01 \u00a74"]),
    ("What restocking fee applies to a return requested more than fourteen days after delivery?",
     ["ADDENDUM-2026-03-01 \u00a72"]),
]
