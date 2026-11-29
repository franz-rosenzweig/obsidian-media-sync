---
type: musicRelease
subType: Album
title: "{{ title }}"
englishTitle: "{{ englishTitle }}"
year: "{{ year }}"
dataSource: "{{ dataSource }}"
url: "{{ url }}"
id: "{{ id }}"
listened: false
status: to-listen
rating:
image: "{{ image }}"
genres: "{{ genres }}"
artists: "[[{{ artists }}]]"
onlineRating: "{{ rating }}"
categories: "[[Music]]"
tags:
  - music
  - references
  - mediaDB/music/Album
---

<!-- Cover -->
![cover|250]({{ image }})

# {{ title }} ({{ year }})

**Artist(s):** [[{{ artists }}]]  
**Genres:** {{ genres }}  
**Release year:** {{ year }}  
**MusicBrainz link:** [Link]({{ url }})  
**Rating (online):** {{ rating }}/10  
**My rating:** —  
**Status:** to-listen  

---

## Notes
- 

## Metadata
| Field | Value |
|---|---|
| MBID | {{ id }} |