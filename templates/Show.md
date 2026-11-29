---
type: series
subType: "{{ subType }}"
title: "{{ title }}"
englishTitle: "{{ englishTitle }}"
year: "{{ year }}"
dataSource: "{{ dataSource }}"
url: "{{ url }}"
id: "{{ id }}"
watched: false
status: to-watch
rating:
episodes: "{{ episodes }}"
duration: "{{ duration }}"
airedFrom: "{{ airedFrom }}"
airedTo: "{{ airedTo }}"
airing: "{{ airing }}"
image: "{{ image }}"
onlineRating: "{{ onlineRating }}"
plot: ""
categories: "[[Shows]]"
anime: false
tags:
  - shows
  - references
  - mediaDB/tv/series
---

<!-- Poster -->
![poster|250]({{ image }})

# {{ title }} ({{ year }})

**Created by / Writers:** {{ ENUM:writer }}  
**Cast:** {{ ENUM:actors }}  
**Genres:** {{ ENUM:genres }}  
**Studio:** {{ ENUM:studio }}  
**Streaming:** {{ ENUM:streamingServices }}  

**Episodes (reported):** {{ episodes }}  
**Runtime (per ep):** {{ duration }}  
**Air dates:** {{ airedFrom }} — {{ airedTo }}  
**Airing now:** {{ airing }}  
**Online data:** [Link]({{ url }})  
**Online rating:** {{ onlineRating }}/10  
**My rating:** —  
**Status:** to-watch

---

## Overview
{{ plot }}

## Notes
- 