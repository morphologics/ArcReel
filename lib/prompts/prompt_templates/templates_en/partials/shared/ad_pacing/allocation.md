General rules (apply to all tiers):

- hook and cta are absolute-duration sections (hook 2-4s, cta 3-6s) and do not scale proportionally with the tier; extra seconds go first to selling_point/demo, then to trust
- price_promo always sits immediately before cta, forming the "conversion closing block"
- Even if the hook is not a product shot, the product should enter the frame within the first 3 seconds (text / a close-up / hand-held all count)
- A single section longer than 6 seconds must be split into multiple shots; the whole-video average is 3-5 seconds/shot, with 2-3 second quick cuts allowed at the opening; err on the side of more shots rather than fewer (multiple scenes and angles are backed by official platform data)
- The 30-second tier is the default recommended tier; the 90-second tier is organized as a "mini story" rather than a flat list of selling points, and only suits high-ticket products / products that need customer education

{{ variant("shared/ad_pacing/tier", ad_duration_tier) }}
{% if off_tier_target_duration %}

The target total duration of {{ off_tier_target_duration }} seconds is not one of the approved tiers; adapt the allocation template of the nearest tier, {{ ad_duration_tier }} seconds, proportionally to {{ off_tier_target_duration }} seconds: hook and cta are absolute-duration sections and keep their original seconds; the amount stretched or shrunk goes, per the general rules, first to selling_point/demo, then to trust.
{% endif %}