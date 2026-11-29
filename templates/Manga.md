---
type: manga
title: "{{ title }}"
englishTitle: "{{ englishTitle }}"
year: "{{ year }}"
dataSource: "{{ dataSource }}"
url: "{{ url }}"
id: "{{ id }}"
pubStatus: "{{ status }}"
status: to-read
rating:
read: false
chapters: "{{ chapters }}"
volumes: "{{ volumes }}"
publishedFrom: "{{ publishedFrom }}"
publishedTo: "{{ publishedTo }}"
image: "{{ image }}"
genres: "{{ ENUM:genres }}"
plot: ""
categories: "[[Manga]]"
tags:
  - manga
  - references
  - mediaDB/manga/light-novel
---

<!-- Cover -->
![cover|250]({{ image }})

# {{ title }} ({{ year }})

**English title:** {{ englishTitle }}  
**Authors / Artists:** {{ ENUM:authors }}  
**Genres:** {{ ENUM:genres }}  
**Alternate titles:** {{ ENUM:alternateTitles }}  
**Chapters:** {{ chapters }}  
**Volumes:** {{ volumes }}  
**Published:** {{ publishedFrom }} — {{ publishedTo }}  
**Publication status:** {{ status }}  
**MAL link:** [Link]({{ url }})  
**Online rating:** {{ onlineRating }}/10  
**My rating:** —  

---

## Synopsis
{{ plot }}

## Notes
- 