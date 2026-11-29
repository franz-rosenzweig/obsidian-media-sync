---
type: movie
subType: "{{ subType }}"
title: "{{ title }}"
englishTitle: "{{ englishTitle }}"
year: "{{ year }}"
dataSource: "{{ dataSource }}"
url: "{{ url }}"
id: "{{ id }}"
watched: false
consuming: false
status: to-watch
rating:
duration: "{{ duration }}"
premiere: "{{ premiere }}"
image: "{{ image }}"
studio: "{{ studio }}"
onlineRating: "{{ onlineRating }}"
directors: "{{ ENUM:director }}"
plot: ""
categories: "[[Movies]]"
anime: false
tags:
  - movies
  - references
  - mediaDB/tv/movie
---

<!-- Poster -->
![poster|250]({{ image }})

# {{ title }} ({{ year }})

**Directed by:** {{ ENUM:director }}  
**Written by:** {{ ENUM:writer }}  
**Studio:** {{ studio }}  
**Cast:** {{ ENUM:actors }}  
**Runtime:** {{ duration }}  
**Genres:** {{ ENUM:genres }}  
**Released:** {{ premiere }}  
**Streaming:** {{ ENUM:streamingServices }}  
**Online data:** [Link]({{ url }})  
**Online rating:** {{ onlineRating }}/10  
**My rating:** —  
**Status:** to-watch

---

## Overview
{{ plot }}

## Notes
- 