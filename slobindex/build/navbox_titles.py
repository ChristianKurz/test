"""Non-editorial link targets (authority-control and metadata templates).

These titles are not editorial links: a citation/metadata formatter appends them
to the footer of hundreds of thousands of pages, so they show up as top inbound
nodes without carrying meaning for topic exploration.

Measured on dewiki 20261101 AFTER dedupe (136,508,636 edges):

  Virtual International Authority File   782,487
  Gemeinsame Normdatei                   738,326
  Webarchivierung                        455,085
  Internet Archive                       450,836
  Library of Congress Control Number     448,830
  Höhe über dem Meeresspiegel            241,018
  Geographische Koordinaten              185,257
  IMDb                                   178,229
  Deutsche Nationalbibliothek            172,926
  World Geodetic System 1984             164,933

IMPORTANT — what this list is for. It is NOT a size optimisation:
`build_links.py --drop-navboxes` removes only ~3.9M of 136.5M edges (2.9%), and
the top 300 inbound targets together are just 10.7%. The link graph's size is
inherent to dewiki, not an artefact of templates. The list exists so that
`wiki_map` can exclude these from "see also" suggestions, and so a build can
save a few percent when disk is tight.

Titles are folded (case/diacritics-insensitive) before comparison.
"""

NAVBOX_TITLES = (
    # authority control / metadata
    "Virtual International Authority File",
    "Gemeinsame Normdatei",
    "Library of Congress Control Number",
    "Deutsche Nationalbibliothek",
    "Deutsche Biographie",
    "Nationalbibliothek",
    "Integrated Authority File",
    "Bibliothèque nationale de France",
    "Open Library",
    "MusicBrainz",
    "ISNI",
    "SUDOC",
    "VIAF",
    "GND",
    "LCCN",
    # web archiving / citation plumbing
    "Webarchivierung",
    "Internet Archive",
    "Digital Object Identifier",
    "Internationale Standardnummer für fortlaufende Sammelwerke",
    # geodata boilerplate
    "Höhe über dem Meeresspiegel",
    "Geographische Koordinaten",
    "World Geodetic System 1984",
    "Positionskarte",
    "Georeferenz",
    "Koordinaten",
    "Normdaten",
    # media databases
    "IMDb",
    "Discogs",
    "AllMovie",
    "Filmportal",
)
